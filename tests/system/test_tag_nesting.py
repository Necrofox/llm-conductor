"""Exercise the tag policy through CLI inference, reuse, and human review."""
import signal

import pytest
import responses

from llm_conductor.cli.heartbeat import HeartbeatWriter
from llm_conductor.constants import (
    EXIT_FAILURE_RATIO_EXCEEDED,
    EXIT_INTERRUPTED,
    EXIT_SUCCESS,
    EXIT_USAGE_ERROR,
    LEAF_SKIP_REASON_TRANSLATION_DEGRADED,
    LEAF_STATUS_SKIPPED,
    LEAF_STATUS_VERIFY_SKIPPED,
    VALIDATION_REASON_INVALID_TAG_NESTING,
)
from llm_conductor.core import shutdown
from llm_conductor.core.cache import CacheManager
from tests.support import OLLAMA_URL, ollama_reply
from tests.system.test_resume import _accepted

RUN = ('run', '--target', 'sample.json')
TRANSLATE = (*RUN, '--stage', 'translate')
VERIFY = (*RUN, '--stage', 'verify')
EXPORT = ('export', '--target', 'sample.json', '--package', 'review.json')
IMPORT = ('import', '--target', 'sample.json', '--package', 'review.json')
SOURCE = '<i><b>Open {0}</b></i>'
GOOD = '<i><b>Открой {0}</b></i>'
CROSSED = '<i><b>Открой {0}</i></b>'
GOOD_REPLY = '[T0][T1]Открой [T2][T3][T4]'
CROSSED_REPLY = '[T0][T1]Открой [T2][T4][T3]'


@pytest.fixture
def scripted():
    # Assert request counts in the test body so missing calls fail the behavior check.
    with responses.RequestsMock(assert_all_requests_are_fired=False) as server:
        yield server


def _reply(server, *texts):
    for text in texts:
        server.add(responses.POST, OLLAMA_URL, json=ollama_reply(text))


def _configure(workspace, **overrides):
    settings = {
        'preflight__check_availability': False,
        'resilience__fail_on_any_error': True,
        'resilience__max_failure_ratio': 1.0,
    }
    workspace.write_configs(**(settings | overrides))


@pytest.mark.parametrize('switches', [{}, {'check_tag_nesting': True, 'enabled': False}])
def test_default_and_master_switch_preserve_marker_only_behavior(workspace, scripted, run_main, switches):
    _configure(workspace, **{f'validation__{key}': value for key, value in switches.items()})
    workspace.write_json('sample.json', {'line': SOURCE})
    _reply(scripted, CROSSED_REPLY)
    assert run_main(*TRANSLATE) == EXIT_SUCCESS
    assert len(scripted.calls) == 1
    assert workspace.read_json(workspace.result('final')) == {'line': CROSSED}


@pytest.mark.parametrize('stage', ['translation', 'verification'])
def test_rejected_nesting_keeps_stage_fallback_status_and_paid_usage(
        workspace, scripted, run_main, capsys, stage):
    _configure(workspace, validation__check_tag_nesting=True,
               validation__save_rejected_replies=True)
    workspace.write_json('sample.json', {'line': SOURCE})
    if stage == 'verification':
        _reply(scripted, GOOD_REPLY)
    _reply(scripted, CROSSED_REPLY)
    assert run_main(*RUN) == EXIT_FAILURE_RATIO_EXCEEDED
    assert len(scripted.calls) == (1 if stage == 'translation' else 2)
    fallback = SOURCE if stage == 'translation' else GOOD
    assert workspace.read_json(workspace.result('final')) == {'line': fallback}
    statuses = workspace.read_json(workspace.result('leaves'))['leaves']['["line"]']
    assert statuses[stage]['error_kind'] == VALIDATION_REASON_INVALID_TAG_NESTING
    if stage == 'translation':
        assert statuses['verification']['reason'] == 'translation_degraded'
    assert 'expected </b>' in capsys.readouterr().out
    usage = workspace.read_json('result/sample.json/usage.json')
    attempt = usage['attempts'][-1]
    assert attempt['outcome'] == 'rejected'
    assert attempt['failure_kind'] == VALIDATION_REASON_INVALID_TAG_NESTING
    assert attempt['prompt_tokens'] == 7
    assert len(list((workspace.root / 'logs' / 'rejected' / stage).glob('*.meta.json'))) == 1
    view = 'translated' if stage == 'translation' else 'redacted'
    assert _accepted(workspace, view) == {}
    cache = f'cache/{stage}_cache.json'
    assert not workspace.exists(cache) or not workspace.read_json(cache)


def test_malformed_stage_input_warns_but_marker_validation_still_applies(
        workspace, scripted, run_main, capsys):
    _configure(workspace, validation__check_tag_nesting=True)
    malformed = '<i><b>Open {0}</i></b>'
    workspace.write_json('sample.json', {'keep': malformed, 'bad_reply': 'Later ' + malformed})
    _reply(scripted, GOOD_REPLY, '[T0][T1]Открой [T2][T3]')
    assert run_main(*TRANSLATE) == EXIT_FAILURE_RATIO_EXCEEDED
    assert len(scripted.calls) == 2
    assert workspace.read_json(workspace.result('final')) == {
        'keep': CROSSED, 'bad_reply': 'Later ' + malformed,
    }
    output = capsys.readouterr().out
    assert output.count('tag_nesting_skipped') == 2
    assert 'tag_marker_mismatch[missing=[T4]]' in output


def test_whole_fragments_move_with_attributes_and_void_tags(workspace, scripted, run_main):
    _configure(workspace, validation__check_tag_nesting=True,
               processing__mask_pattern=r"""<(?:"[^"]*"|'[^']*'|[^>"'])+>|\{\d+\}|\n""")
    workspace.write_json('sample.json', {'line': """<custom title="a>b"><b>First</b></custom> <br> <link='id'>Last</link>"""})
    _reply(scripted, '[T5]Последний[T6] [T4] [T0][T1]Первый[T2][T3]')
    assert run_main(*TRANSLATE) == EXIT_SUCCESS
    assert len(scripted.calls) == 1
    assert workspace.read_json(workspace.result('final')) == {
        'line': """<link='id'>Последний</link> <br> <custom title="a>b"><b>Первый</b></custom>""",
    }


@pytest.mark.parametrize('continued', [False, True])
def test_enabling_validation_rechecks_old_cache_and_progress(
        workspace, scripted, run_main, capsys, mocker, continued):
    _configure(workspace)
    workspace.write_json('sample.json', {'bad': SOURCE, 'good': 'Hello'})
    _reply(scripted, CROSSED_REPLY, 'Привет')
    assert run_main(*TRANSLATE, *(['--no-cache'] if continued else [])) == EXIT_SUCCESS
    before = _accepted(workspace, 'translated')
    assert before['["bad"]']['value'] == CROSSED
    _configure(workspace, validation__check_tag_nesting=True)
    flags = ('--continue',) if continued else ()
    if continued:
        assert run_main(*TRANSLATE, '--dry-run', *flags) == EXIT_SUCCESS
        assert 'confirmed 1, resume miss 1' in capsys.readouterr().out
        assert _accepted(workspace, 'translated') == before
        assert not workspace.exists('cache/translation_cache.json')
    cache_set = mocker.spy(CacheManager, 'set')
    _reply(scripted, GOOD_REPLY)
    assert run_main(*TRANSLATE, *flags) == EXIT_SUCCESS
    assert len(scripted.calls) == 3
    assert workspace.read_json(workspace.result('final')) == {'bad': GOOD, 'good': 'Привет'}
    after = _accepted(workspace, 'translated')
    assert {key: row['cache_key'] for key, row in before.items()} == {
        key: row['cache_key'] for key, row in after.items()
    }
    assert all(call.args[3] != CROSSED for call in cache_set.call_args_list)


def test_invalid_cached_nesting_counts_as_a_miss(workspace, scripted, run_main, capsys):
    _configure(workspace)
    workspace.write_json('sample.json', {'bad': SOURCE, 'good': 'Hello'})
    _reply(scripted, CROSSED_REPLY, 'Привет')
    assert run_main(*TRANSLATE) == EXIT_SUCCESS
    capsys.readouterr()

    _configure(workspace, validation__check_tag_nesting=True)
    _reply(scripted, GOOD_REPLY)
    assert run_main(*TRANSLATE) == EXIT_SUCCESS
    assert len(scripted.calls) == 3
    assert workspace.read_json(workspace.result('final')) == {'bad': GOOD, 'good': 'Привет'}
    usage = workspace.read_json('result/sample.json/usage.json')
    assert usage['non_api']['translation']['cache_hit'] == 1
    output = capsys.readouterr().out
    assert 'ignoring cache answer: invalid_tag_nesting' in output
    assert 'Translation cache: 2 requests, 1 hits (50.00%)' in output


def test_changing_void_list_rechecks_a_previously_accepted_answer(
        workspace, scripted, run_main, capsys):
    _configure(workspace, validation__check_tag_nesting=True, validation__void_tags=['sep'],
               processing__mask_pattern=r'\{\d+\}')
    workspace.write_json('sample.json', {'line': 'Hello {0}'})
    _reply(scripted, 'Привет <sep>[T0]')
    assert run_main(*TRANSLATE) == EXIT_SUCCESS
    _configure(workspace, validation__check_tag_nesting=True, validation__void_tags=[],
               processing__mask_pattern=r'\{\d+\}')
    assert run_main(*TRANSLATE, '--continue', '--dry-run') == EXIT_SUCCESS
    assert 'confirmed 0, resume miss 1' in capsys.readouterr().out
    _reply(scripted, 'Привет <sep/>[T0]')
    assert run_main(*TRANSLATE, '--continue') == EXIT_SUCCESS
    assert len(scripted.calls) == 2
    assert workspace.read_json(workspace.result('final')) == {'line': 'Привет <sep/>{0}'}


@pytest.mark.parametrize('use_progress', [False, True])
def test_verify_only_blocks_an_old_broken_translation(workspace, scripted, run_main, capsys, use_progress):
    _configure(workspace)
    workspace.write_json('sample.json', {'line': SOURCE})
    _reply(scripted, CROSSED_REPLY)
    assert run_main(*TRANSLATE) == EXIT_SUCCESS
    _configure(workspace, validation__check_tag_nesting=True,
               resilience__max_failure_ratio=0.5)
    flags = ()
    if use_progress:
        workspace.write_json(workspace.result('translated'), {'line': GOOD})
        flags = ('--continue',)
    assert run_main(*VERIFY, *flags, '--dry-run') == EXIT_USAGE_ERROR
    assert run_main(*VERIFY, *flags) == EXIT_FAILURE_RATIO_EXCEEDED
    assert len(scripted.calls) == 1
    assert 'Re-run --stage translate' in capsys.readouterr().out
    assert workspace.read_json(workspace.result('final')) == {'line': CROSSED}


@pytest.mark.parametrize('continued', [False, True])
def test_verify_only_checks_nesting_after_content_eligibility(
        workspace, scripted, run_main, capsys, continued):
    _configure(workspace)
    workspace.write_json('sample.json', {'excluded': SOURCE, 'active': 'Hello'})
    _reply(scripted, CROSSED_REPLY, 'Привет')
    assert run_main(*TRANSLATE, '--no-cache') == EXIT_SUCCESS
    capsys.readouterr()

    _configure(workspace, validation__check_tag_nesting=True,
               processing__required_content_pattern='Привет')
    flags = ('--continue',) if continued else ()
    assert run_main(*VERIFY, *flags, '--dry-run', '--preview-prompts') == EXIT_SUCCESS
    assert 'Привет' in capsys.readouterr().out
    assert len(scripted.calls) == 2

    _reply(scripted, 'Здравствуйте')
    assert run_main(*VERIFY, *flags) == EXIT_SUCCESS
    assert len(scripted.calls) == 3
    assert workspace.read_json(workspace.result('final')) == {
        'excluded': CROSSED, 'active': 'Здравствуйте',
    }
    leaves = workspace.read_json(workspace.result('leaves'))['leaves']
    assert leaves['["excluded"]']['verification']['status'] == LEAF_STATUS_SKIPPED
    assert 'translated input has invalid_tag_nesting' not in capsys.readouterr().out


def test_verify_only_checks_nesting_within_the_depth_limit(workspace, scripted, run_main):
    _configure(workspace)
    workspace.write_json('sample.json', {'nested': {'line': SOURCE}, 'active': 'Hello'})
    _reply(scripted, CROSSED_REPLY, 'Привет')
    assert run_main(*TRANSLATE, '--no-cache') == EXIT_SUCCESS

    _configure(workspace, validation__check_tag_nesting=True, limits__max_recursion_depth=1)
    assert run_main(*VERIFY, '--dry-run') == EXIT_SUCCESS
    _reply(scripted, 'Здравствуйте')
    assert run_main(*VERIFY) == EXIT_SUCCESS
    assert len(scripted.calls) == 3
    assert workspace.read_json(workspace.result('final')) == {
        'nested': {'line': CROSSED}, 'active': 'Здравствуйте',
    }


def test_verify_only_preserves_the_degraded_translation_gate(workspace, scripted, run_main):
    _configure(workspace)
    workspace.write_json('sample.json', {'degraded': SOURCE, 'active': 'Hello'})
    _reply(scripted, 'Открой', 'Привет')
    assert run_main(*TRANSLATE, '--no-cache') == EXIT_FAILURE_RATIO_EXCEEDED
    workspace.write_json(workspace.result('translated'), {'degraded': CROSSED, 'active': 'Привет'})

    _configure(workspace, validation__check_tag_nesting=True)
    assert run_main(*VERIFY, '--dry-run') == EXIT_SUCCESS
    _reply(scripted, 'Здравствуйте')
    assert run_main(*VERIFY) == EXIT_FAILURE_RATIO_EXCEEDED
    assert len(scripted.calls) == 3
    assert workspace.read_json(workspace.result('final')) == {
        'degraded': CROSSED, 'active': 'Здравствуйте',
    }
    leaves = workspace.read_json(workspace.result('leaves'))['leaves']
    verification = leaves['["degraded"]']['verification']
    assert verification['status'] == LEAF_STATUS_VERIFY_SKIPPED
    assert verification['reason'] == LEAF_SKIP_REASON_TRANSLATION_DEGRADED


def test_verify_preview_checks_the_effective_translation_from_progress(
        workspace, scripted, run_main, capsys):
    _configure(workspace, validation__check_tag_nesting=True)
    workspace.write_json('sample.json', {'line': SOURCE})
    _reply(scripted, GOOD_REPLY)
    assert run_main(*TRANSLATE, '--no-cache') == EXIT_SUCCESS
    workspace.write_json(workspace.result('translated'), {'line': CROSSED})
    assert run_main(*VERIFY, '--continue', '--dry-run', '--preview-prompts') == EXIT_SUCCESS
    assert GOOD_REPLY in capsys.readouterr().out
    assert len(scripted.calls) == 1
    assert workspace.read_json(workspace.result('translated')) == {'line': CROSSED}


def test_explicit_malformed_draft_is_a_stage_input(workspace, scripted, run_main, capsys):
    _configure(workspace, validation__check_tag_nesting=True)
    workspace.write_json('sample.json', {'line': SOURCE})
    workspace.write_json('draft.json', {'line': CROSSED})
    workspace.write_text('job.toml', '[[targets]]\noriginal="sample.json"\ndraft="draft.json"\n')
    _reply(scripted, GOOD_REPLY)
    assert run_main('run', '--target', 'job.toml') == EXIT_SUCCESS
    assert len(scripted.calls) == 1
    assert 'tag_nesting_skipped' in capsys.readouterr().out


def test_review_dry_run_and_import_apply_the_same_policy_atomically(workspace, scripted, run_main, capsys):
    _configure(workspace, validation__check_tag_nesting=True)
    workspace.write_json('sample.json', {'a': SOURCE, 'b': 'Hello'})
    _reply(scripted, GOOD_REPLY, 'Привет')
    assert run_main(*TRANSLATE, '--no-cache') == EXIT_SUCCESS
    before = _accepted(workspace, 'translated')
    assert run_main(*EXPORT) == EXIT_SUCCESS
    package = workspace.read_json('review.json')
    a, b = package['records']
    b['answer'] = 'Здравствуйте'
    a['answer'] = CROSSED
    workspace.write_json('review.json', package)
    for flags in [('--dry-run',), ()]:
        assert run_main(*IMPORT, *flags) == EXIT_USAGE_ERROR
        assert _accepted(workspace, 'translated') == before
    assert 'invalid_tag_nesting' in capsys.readouterr().out
    a['answer'] = '<i><b>Открыть {0}</b></i>'
    workspace.write_json('review.json', package)
    assert run_main(*IMPORT) == EXIT_SUCCESS
    assert run_main(*TRANSLATE, '--continue') == EXIT_SUCCESS
    assert len(scripted.calls) == 2
    assert workspace.read_json(workspace.result('final')) == {'a': a['answer'], 'b': b['answer']}


def test_old_import_is_rechecked_before_canonical_reuse(workspace, scripted, run_main, capsys):
    _configure(workspace)
    workspace.write_json('sample.json', {'line': SOURCE})
    _reply(scripted, GOOD_REPLY)
    assert run_main(*TRANSLATE, '--no-cache') == EXIT_SUCCESS
    assert run_main(*EXPORT) == EXIT_SUCCESS
    package = workspace.read_json('review.json')
    package['records'][0]['answer'] = CROSSED
    workspace.write_json('review.json', package)
    assert run_main(*IMPORT) == EXIT_SUCCESS
    _configure(workspace, validation__check_tag_nesting=True)
    assert run_main(*TRANSLATE, '--continue', '--dry-run') == EXIT_SUCCESS
    assert 'ignoring import answer' in capsys.readouterr().out
    _reply(scripted, GOOD_REPLY)
    assert run_main(*TRANSLATE, '--continue', '--no-cache') == EXIT_SUCCESS
    assert len(scripted.calls) == 2
    assert workspace.read_json(workspace.result('final')) == {'line': GOOD}


def test_review_does_not_accept_an_edit_for_a_broken_translation_input(
        workspace, scripted, run_main, capsys):
    _configure(workspace)
    workspace.write_json('sample.json', {'line': SOURCE})
    _reply(scripted, CROSSED_REPLY, GOOD_REPLY)
    assert run_main(*RUN, '--no-cache') == EXIT_SUCCESS
    assert run_main(*EXPORT) == EXIT_SUCCESS
    package = workspace.read_json('review.json')
    redacted = next(record for record in package['records'] if record['stage'] == 'redacted')
    redacted['answer'] = '<i><b>Открыть {0}</i></b>'
    workspace.write_json('review.json', package)
    before = _accepted(workspace, 'redacted')
    _configure(workspace, validation__check_tag_nesting=True)
    assert run_main(*IMPORT) == EXIT_USAGE_ERROR
    assert len(scripted.calls) == 2
    assert 'Re-run --stage translate' in capsys.readouterr().out
    assert _accepted(workspace, 'redacted') == before


def test_soft_stop_does_not_publish_an_unvisited_invalid_prior(
        workspace, scripted, run_main, monkeypatch):
    _configure(workspace)
    workspace.write_json('sample.json', {'first': 'Hello', 'bad': SOURCE, 'last': 'Bye'})
    _reply(scripted, 'Привет', CROSSED_REPLY, 'Пока')
    assert run_main(*TRANSLATE, '--no-cache') == EXIT_SUCCESS
    _configure(workspace, validation__check_tag_nesting=True)
    original = HeartbeatWriter.note_leaf

    def note(self):
        original(self)
        if self._leaves_done == 1:
            shutdown.signal_handler(signal.SIGINT, None)

    monkeypatch.setattr(HeartbeatWriter, 'note_leaf', note)
    assert run_main(*TRANSLATE, '--continue', '--no-cache') == EXIT_INTERRUPTED
    assert len(scripted.calls) == 3
    assert workspace.read_json(workspace.result('translated')) == {
        'first': 'Привет', 'bad': SOURCE, 'last': 'Пока',
    }
    assert set(_accepted(workspace, 'translated')) == {'["first"]', '["last"]'}
