"""Production identity vectors, response checks and read-only reuse decisions."""
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from llm_conductor.core.native_identity import domain_digest, valid_digest
from llm_conductor.l10n.context import KeyPath
from llm_conductor.l10n.native_acceptance import (
    Candidate,
    CandidateSource,
    LeafAssessment,
    LeafDecision,
    check_correction,
    final_answer,
)
from llm_conductor.l10n.native_context import NativeContext
from llm_conductor.l10n.native_identity import (
    input_digest,
    native_request_key,
    output_digest,
    request_fingerprint,
    source_digest,
    stage_fingerprint,
)
from llm_conductor.l10n.native_prompt import compile_prompt
from llm_conductor.l10n.native_request import NativeGlossary, prepare_native_request
from llm_conductor.l10n.native_validation import LeafValidator, ResponsePolicy
from llm_conductor.native_config import NativeProfile

FIXTURES = Path(__file__).parents[1] / 'fixtures/contracts/v10'
STRICT = {'length': {'enabled': True, 'max_ratio': 1.0, 'extra_chars': 0}}


def expected(domain, material):
    raw = json.dumps([domain, 10, material], ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode()).hexdigest()


def prepare(text='Open', *, validation=None, stage='transform', path=('title',), filename='a.json',
            prompt='{TEXT}', system='', source=None, terms=None, content=None, api=None, sampling=None):
    profile = NativeProfile.from_toml({
        'schema_version': 10, 'validation': validation or {}, 'content': content or {},
        stage: {'prompts': {'user': prompt, 'system': system}, 'api': api or {}, 'sampling': sampling or {}},
    }, environ={})
    settings = profile.stages[stage]
    template = compile_prompt(stage, settings.system, settings.user)
    glossary = NativeGlossary.compile(terms)
    request = prepare_native_request(stage=settings, template=template, value=text, original='Open',
                                     relative_path=filename, path=KeyPath(path), rules=profile.content,
                                     context=NativeContext.compile(None), glossary=glossary)
    policy = ResponsePolicy.resolve(profile.validation, profile.content, glossary)
    fingerprint = stage_fingerprint(settings, template, profile.content, source_digest(source or {'title': 'Open'}))
    return LeafValidator(request, policy), fingerprint


def bind(*args, **kwargs):
    validator, stage = prepare(*args, **kwargs)
    return LeafAssessment(validator, stage.digest)


def saved(leaf, text, source=CandidateSource.PROGRESS):
    return Candidate(source, leaf.proof.request_key, text, leaf.proof, output_digest(text))


def test_production_domains():
    vectors = json.loads((FIXTURES / 'identity.json').read_text(encoding='utf-8'))['vectors']
    for row in vectors:
        if 'material_utf8' in row:
            assert domain_digest(row['domain'], row['value']) == row['digest'], row['id']
    for bad in ['a' * 32, 'A' * 64, 'sha256:' + 'a' * 64, 42]:
        assert not valid_digest(bad)
    assert input_digest('X') != output_digest('X')
    assert input_digest(' X') != input_digest('X')
    assert output_digest('é') != output_digest('e\u0301')


def test_production_effective_vectors():
    data = json.loads((FIXTURES / 'identity-effective.json').read_text(encoding='utf-8'))
    for case in data['cases']:
        raw = case['raw']
        target = data['expectations'][case['expected']]
        validator, stage = prepare(raw['input_text'], validation=raw['validation'], api=raw['api'],
                                   source=raw['source'], prompt=raw['prompt'], system=raw['system'],
                                   content=raw['content'], sampling={raw['api']['protocol'].lower(): raw['sampling']})
        request = validator.request
        original = request.payload
        identity = request_fingerprint(request)
        assert identity.digest == native_request_key(request) == target['request_digest'], case['id']
        assert stage.digest == target['stage_digest'], case['id']
        assert request.payload == original
        assert stage.components == {k: expected('stage_component', [k, v])
                                    for k, v in target['stage_material'].items()}
        fields = {k: target['stage_material'][k] for k in ('protocol', 'endpoint', 'model', 'system', 'sampling')}
        fields.update(content=target['stage_material']['content_digest'], input_text=raw['input_text'],
                      prompt=raw['prepared_user'])
        assert identity.components == {k: expected('request_component', [k, v]) for k, v in fields.items()}
        assert validator.saved(raw['saved_answer']).result.accepted is case['eligible']


def test_stage_fingerprint_rejects_unverified_source_or_unrelated_template():
    profile = NativeProfile.from_toml({
        'schema_version': 10, 'transform': {'prompts': {'user': '{TEXT}', 'system': ''}},
    }, environ={})
    stage = profile.stages['transform']
    valid = compile_prompt(stage.name, stage.system, stage.user)
    wrong = compile_prompt(stage.name, stage.system, 'Other {TEXT}')
    for template, digest in [(valid, 'short'), (wrong, source_digest('Open'))]:
        with pytest.raises(ValueError, match='stage source or mismatched'):
            stage_fingerprint(stage, template, profile.content, digest)


def test_address_and_source_are_separate_from_effective_request():
    a = bind(path=(0,))
    b = bind(path=('0',), filename='b.json', source={'other': 1})
    assert a.proof.request_key == b.proof.request_key
    assert a.proof.stage_fingerprint != b.proof.stage_fingerprint
    assert not b.check(saved(a, 'Open')).result.accepted
    assert b.check(Candidate(CandidateSource.CACHE, a.proof.request_key, 'Open')).result.accepted
    assert bind(path=('a',), prompt='{KEY_PATH}{TEXT}').proof.request_key != bind(
        path=('b',), prompt='{KEY_PATH}{TEXT}').proof.request_key
    assert bind('<a>Open').proof.request_key != bind('<b>Open').proof.request_key
    assert bind(' Open ').proof.request_key != a.proof.request_key
    assert bind('Other').proof.stage_fingerprint == a.proof.stage_fingerprint


@pytest.mark.parametrize('change', [
    {'api': {'model': 'other'}}, {'api': {'endpoint': 'https://fixture.invalid/api/chat'}},
    {'system': 'task'}, {'prompt': 'task {TEXT}'}, {'content': {'protect_pattern': 'X'}},
    {'sampling': {'ollama': {'temperature': 0.42}}},
])
def test_effective_generation_changes(change):
    before, after = bind().proof, bind(**change).proof
    assert before.request_key != after.request_key
    assert before.stage_fingerprint != after.stage_fingerprint


def test_order_and_non_generation_settings():
    a, b = [bind(sampling={'ollama': {'stop_sequences': stops}}).proof for stops in (['a', 'b'], ['b', 'a'])]
    assert a.request_key != b.request_key and a.stage_fingerprint != b.stage_fingerprint
    assert bind().proof == bind(api={'timeout_seconds': 35, 'keep_alive': '3m', 'api_key': 'secret'}).proof


@pytest.mark.parametrize('policy', [
    STRICT, {'enabled': False}, {'scripts': {'enabled': True, 'allowed': ['cyrillic'], 'latin_policy': 'reject'}},
    {'tag_nesting': {'enabled': True, 'void_tags': ['br']}},
])
def test_policy_is_not_identity(policy):
    assert bind(validation=policy).proof == bind().proof


def test_restored_fragment_provenance_and_master():
    text = ' <b>Open\n{0}</b> '
    validator, _ = prepare(text)
    valid = text.replace('Open', 'Открыть')
    raw = validator.request.masked_text.replace('Open', 'Открыть')
    assert validator.raw(raw).value == valid
    assert validator.saved(valid).value == valid
    assert not validator.raw(valid).result.accepted
    for bad in [raw + '[T0]', raw + '[T99]', raw + '\n', raw + '<i>', 'plain']:
        assert not validator.raw(bad).result.accepted
    for bad in [valid + '<b>', valid.replace('{0}', '{1}'), valid.replace('\n', ''), valid.replace('<b>', '')]:
        assert not validator.saved(bad).result.accepted
    disabled, _ = prepare(text, validation={'enabled': False, **STRICT})
    assert disabled.saved('Missing everything').result.accepted
    assert disabled.raw('Missing everything').result.accepted
    assert not disabled.saved(4).result.accepted
    assert not disabled.raw(None).result.accepted
    assert not disabled.raw('').result.accepted
    assert not disabled.saved('\ud800').result.accepted
    assert not disabled.raw('\ud800').result.accepted


def test_saved_exact_fragments_and_multiplicity():
    validator, _ = prepare('x-A x-A x-B', content={'protect_pattern': '(?<=x-)[AB]'})
    assert validator.saved('B A A').result.accepted
    assert not validator.saved('B A').result.accepted
    assert not validator.saved('B A A A').result.accepted


@pytest.mark.parametrize('stage', ['transform', 'refine'])
def test_current_core_length_and_restoration(stage):
    validator, _ = prepare(' \tHi  ', stage=stage,
                           validation={'length': {'enabled': True, 'max_ratio': 1.5, 'extra_chars': 1}})
    for word, accepted in [('abcd', True), ('abcde', False)]:
        assert validator.raw(word).result.accepted is accepted
        assert validator.saved(' \t' + word + '  ').result.accepted is accepted
    assert not validator.saved(' \tabcd   ').result.accepted


def test_full_glossary_and_warnings_are_per_recipient():
    scripts = {'enabled': True, 'allowed': ['cyrillic'], 'latin_policy': 'reject'}
    a = bind('дом', validation={'scripts': scripts}, terms={'cat': 'Z'})
    b = bind('дом', validation={'scripts': scripts})
    assert a.proof == b.proof
    assert not a.validator.request.glossary_entries
    assert a.validator.saved('Z').result.accepted
    assert not b.validator.saved('Z').result.accepted
    assert not b.validator.saved('京都').result.accepted
    warning = bind('дом', validation={'scripts': {**scripts, 'latin_policy': 'warn'}})
    result = warning.select([saved(a, 'Z')])
    assert result.accepted and result.answer.result.warning


def test_bad_nesting_disables_only_this_leaf():
    policy = {'tag_nesting': {'enabled': True}, **STRICT}
    bad, _ = prepare('<b>Open', validation=policy)
    good, _ = prepare('<b>Open</b>', validation=policy)
    assert bad.input_problem and not good.input_problem
    assert bad.saved('<b>OK').result.accepted
    assert not bad.saved('<b>Longer').result.accepted
    assert not good.saved('</b>OK<b>').result.accepted
    assert good.saved('<b>OK</b>').result.accepted


@pytest.mark.parametrize('source', list(CandidateSource)[:-1])
def test_ordered_search_and_current_policy(source):
    loose, strict = bind(), bind(validation=STRICT)
    candidate = saved(loose, 'Longer', source)
    eligible = Candidate(CandidateSource.CACHE, strict.proof.request_key, 'Ok')
    assert loose.select([candidate]).accepted
    assert loose.select([candidate]).result_source == (
        'resume' if source in (CandidateSource.PROGRESS, CandidateSource.CORRECTION) else source.value)
    assert strict.select([candidate]).result_source is None
    result = strict.select([candidate, eligible])
    assert result.answer.value == 'Ok' and len(result.rejected) == 1
    assert not strict.select([eligible], accepted_only=True).accepted
    assert loose.select([candidate]).accepted
    assert not loose.select([replace(candidate, revoked=True)]).accepted
    assert not loose.select([replace(candidate, request_key='')]).accepted


def test_import_all_recipients_and_concurrent_dedup():
    a, b = bind(), bind(validation=STRICT, filename='b.json')
    key = a.proof.request_key
    assert check_correction(key, 'Longer', (a, b)).failure.index == 1
    assert check_correction(key, 'Fine', (a, b)).accepted
    assert check_correction('wrong', 'Fine', (a,)).failure.index == 0
    with pytest.raises(ValueError):
        check_correction(key, 'Fine', ())
    value = Candidate(CandidateSource.DEDUP, key, 'Longer')
    with ThreadPoolExecutor(max_workers=4) as executor:
        assert list(executor.map(lambda leaf: leaf.select([value]).accepted, [a, b, b, a] * 10)) == [
            True, False, False, True] * 10


def test_transform_and_frozen_proof_and_fallback():
    base = bind()
    accepted = base.select([saved(base, 'Draft')])
    validator, stage = prepare('Draft', stage='refine')
    validator = replace(validator, policy=base.validator.policy)
    dependent = LeafAssessment(validator, stage.digest, transform=accepted, transform_fingerprint=base.fingerprint)
    assert dependent.proof.dependency_digest == expected('refine_dependency', {
        'input_kind': 'accepted_transform', 'input_digest': input_digest('Draft'), 'draft_digest': None})
    answer = saved(dependent, 'Result')
    assert dependent.select([answer]).accepted
    for prior in (None, base.select([]), base.select([saved(base, 'New')])):
        blocked = LeafAssessment(validator, stage.digest, transform=prior, transform_fingerprint=base.fingerprint)
        assert blocked.proof is None and not blocked.select([answer]).accepted
    frozen = LeafAssessment(validator, stage.digest, draft_digest=source_digest({'title': 'Draft'}))
    assert frozen.proof.input_kind == 'frozen_draft'
    assert not frozen.select([answer]).accepted
    own = saved(frozen, 'Frozen')
    assert frozen.select([own]).accepted
    changed = LeafAssessment(validator, stage.digest, draft_digest=source_digest({'title': 'Draft', 'n': 1}))
    assert not changed.select([own]).accepted
    assert not base.check(replace(saved(base, 'Draft'), output_digest='')).result.accepted
    assert not base.check(replace(saved(base, 'Draft'), proof=None)).result.accepted
    complete = final_answer('Open', transform=accepted, refine=dependent.select([answer]))
    assert complete.complete and complete.value == 'Result'
    fallback = final_answer('Open', transform=accepted, refine=dependent.select([]))
    assert not fallback.complete and fallback.value == 'Draft'
    assert final_answer('Open', transform=base.select([])).value == 'Open'
    with pytest.raises(ValueError, match='original leaf'):
        final_answer('Different', transform=accepted)
    stale = dependent.select([answer])
    assert final_answer('Open', transform=base.select([]), refine=stale).value == 'Open'
    changed = final_answer('Open', transform=base.select([saved(base, 'Changed')]), refine=stale)
    assert not changed.complete and changed.value == 'Changed'
    assert not final_answer('Open', refine=stale).complete
    assert final_answer('Open', refine=frozen.select([own])).complete
    assert final_answer('Open', refine=frozen.select([])).value == 'Open'
    other = bind(filename='b.json')
    with pytest.raises(ValueError, match='different addresses'):
        final_answer('Open', transform=other.select([saved(other, 'Draft')]), refine=stale)
    with pytest.raises(ValueError, match='refine selection'):
        final_answer('Open', transform=accepted, refine=accepted)
    with pytest.raises(ValueError, match='transform selection'):
        final_answer('Open', transform=stale)
    with pytest.raises(ValueError, match='independent'):
        final_answer('Open', transform=accepted, refine=frozen.select([own]))
    with pytest.raises(ValueError, match='required stage'):
        final_answer('Open')


@pytest.mark.parametrize('name,configured', [('Ä', 'Ä'), ('BR', 'br'), ('br', 'BR'), ('ui:Icon', 'UI:ICON')])
def test_void_names_keep_ascii_only_folding(name, configured):
    text = f'<{name}><b>Open</b>'
    validator, _ = prepare(text, validation={'tag_nesting': {'enabled': True, 'void_tags': [configured]}})
    assert validator.input_problem is None
    assert validator.raw(validator.request.masked_text).value == text
    assert validator.saved(text).result.accepted
    for check in (validator.saved(f'</b><{name}><b>Open'), validator.raw('[T2][T0][T1]Open')):
        assert not check.result.accepted and check.result.reason == 'invalid_tag_nesting'
    for voids in ([], ['ä']):
        bad, _ = prepare(text, validation={'tag_nesting': {'enabled': True, 'void_tags': voids}})
        assert bad.input_problem


def test_proof_is_derived_and_paths_are_typed():
    leaf = bind(path=(0,))
    other = bind('Different', path=(0,))
    with pytest.raises(ValueError, match='fingerprint'):
        LeafAssessment(other.validator, leaf.proof)
    with pytest.raises((TypeError, ValueError), match='init=False'):
        replace(other, proof=leaf.proof)
    assert replace(leaf, validator=other.validator).proof == other.proof
    for path in ((False,), (0.0,), (-1,), ('\ud800',), [0]):
        with pytest.raises(ValueError, match='address'):
            replace(leaf.proof, path=path)
    row = saved(leaf, 'Value')
    for change in ({'path': ('0',)}, {'relative_path': 'b.json'}, {'stage': 'refine'},
                   {'input_digest': input_digest('Different')}, {'stage_fingerprint': other.proof.request_key}):
        assert not leaf.check(replace(row, proof=replace(leaf.proof, **change))).result.accepted
    assert not leaf.check(replace(row, source=CandidateSource.MODEL)).result.accepted


def test_refine_rejects_old_policy_fingerprint_and_conflicting_evidence():
    base = bind()
    old = base.select([saved(base, 'Long draft')])
    strict = bind(validation=STRICT)
    assert not strict.select([saved(base, 'Long draft')]).accepted
    with pytest.raises((TypeError, ValueError), match='evidence'):
        replace(old.decision, assessment=strict)
    with pytest.raises(TypeError, match='evidence'):
        LeafDecision(strict, old.answer)
    rebound = replace(old.decision, assessment=strict, evidence=saved(base, 'Long draft'))
    assert not rebound.answer.result.accepted
    validator, stage = prepare('Long draft', stage='refine', validation=STRICT)
    for policy, fingerprint in [(strict.validator.policy, base.fingerprint),
                                (base.validator.policy, input_digest('other')), (base.validator.policy, None)]:
        context = LeafAssessment(replace(validator, policy=policy), stage.digest, transform=old,
                                 transform_fingerprint=fingerprint)
        assert context.proof is None and context.check(saved(base, 'x')).result.reason == 'dependency_missing'
    with pytest.raises(ValueError, match='draft'):
        LeafAssessment(validator, stage.digest, transform=old, draft_digest=source_digest('Draft'))
    with pytest.raises(ValueError, match='draft'):
        LeafAssessment(base.validator, base.fingerprint, transform=old)
    with pytest.raises(ValueError, match='fingerprint'):
        LeafAssessment(validator, 'x')


@pytest.mark.parametrize('source', list(CandidateSource)[:-1])
def test_full_keys_order_and_lazy_readers(source):
    leaf = bind(validation=STRICT)
    good = saved(leaf, 'OK', source)
    wrong = replace(good, request_key=bind('other').proof.request_key)

    def candidates():
        yield wrong
        yield saved(leaf, 'longer', source)
        yield good
        pytest.fail('read beyond first hit')

    result = leaf.select(candidates())
    assert result.accepted and result.answer.value == 'OK'
    assert [r.reason for r in result.rejected] == ['request_key_mismatch', 'response_too_long']

    def forbidden():
        pytest.fail('offline cache read')
        yield good

    offline = leaf.select([good], accepted_only=True, reuse=forbidden())
    assert offline.accepted == (source in (CandidateSource.PROGRESS, CandidateSource.CORRECTION))
    assert not leaf.select([], accepted_only=True, reuse=forbidden()).accepted
    if offline.accepted:
        assert not leaf.select([replace(good, value='New')], accepted_only=True).accepted
        assert not leaf.select([replace(good, output_digest=output_digest('Other'))], accepted_only=True).accepted
        assert offline.result_source == 'resume' and offline.answer == result.answer


@pytest.mark.parametrize('text', ['x-A A', 'A x-A'])
def test_contextual_fragment_round_trip_or_rejection(text):
    validator, _ = prepare(text, content={'protect_pattern': '(?<=x-)A'})
    for raw in (validator.request.masked_text, 'A [T0]', '[T0] A', 'A', '[T0][T0]'):
        assert not validator.raw(raw).result.accepted
    assert not validator.saved(text).result.accepted
    for raw in ('[T0] ok', 'ok [T0]'):
        checked = validator.raw(raw)
        assert checked.result.accepted and validator.saved(checked.value) == checked


def test_correction_warnings_have_recipient_addresses_and_do_not_reject():
    policy = {'scripts': {'enabled': True, 'allowed': ['cyrillic'], 'latin_policy': 'warn'},
              'tag_nesting': {'enabled': True}}
    a = bind('<b>дом')
    b = bind('<b>дом', filename='b.json', validation=policy)
    key = a.proof.request_key
    check = check_correction(key, '<b>Z', iter([a, b]))
    assert check.accepted and check.failure is None
    assert [(w.index, w.address, w.code) for w in check.warnings] == [
        (1, b.address, 'tag_nesting_skipped'), (1, b.address, 'unexpected_latin')]
    c = bind('<b>дом', filename='c.json', validation=STRICT)
    failed = check_correction(key, '<b>Longer', iter([a, b, c]))
    assert not failed.accepted and failed.failure.address == c.address
    assert failed.failure.index == 2 and failed.failure.code == 'response_too_long'
    assert failed.warnings == check.warnings


def test_correction_blocked_and_unrelated_request_have_distinct_codes():
    validator, stage = prepare('Draft', stage='refine')
    blocked = LeafAssessment(validator, stage.digest)
    other = bind()
    check = check_correction(other.proof.request_key, 'OK', [other, blocked])
    assert not check.accepted and check.failure.code == 'dependency_missing'
    assert check.failure.address == blocked.address
    check = check_correction(bind('Different').proof.request_key, 'OK', [other])
    assert check.failure.code == 'request_key_mismatch'
    assert check.failure.address == other.address


def test_validator_rejects_foreign_content_rules():
    wrong = bind(content={'protect_pattern': 'X'})
    with pytest.raises(ValueError, match='Content policy'):
        LeafValidator(bind().validator.request, wrong.policy)
