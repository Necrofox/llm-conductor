"""Verify the frozen v10 specifications and independent conformance data."""
from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, validators

from llm_conductor.core.io import FileOperations
from tests.meta.v10_prompt_reference import (
    authored_prompt_outcome,
    effective_system_reference,
)

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = ROOT / 'doc' / 'contracts'
FIXTURES = ROOT / 'tests' / 'fixtures' / 'contracts' / 'v10'
IO = FileOperations()
ContractValidator = validators.extend(
    Draft202012Validator,
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine('integer', lambda _, value: type(value) is int),
)


def read(path):
    return IO.read_json(str(path))


def canonical(value):
    """Reference serialization for checking the independently stored bytes."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(domain, value):
    return hashlib.sha256(canonical([domain, 10, value]).encode('utf-8')).hexdigest()


@pytest.fixture(scope='module')
def managed_schema():
    schema = read(CONTRACTS / 'managed-v10.schema.json')
    Draft202012Validator.check_schema(schema)
    return schema


def test_golden_digest_material_and_domains():
    fixture = read(FIXTURES / 'identity.json')
    actual = {}
    for row in fixture['vectors']:
        if 'material_utf8' in row:
            serialized = canonical([row['domain'], fixture['version'], row['value']])
            assert serialized == row['material_utf8'], row['id']
            material = row['material_utf8'].encode('utf-8')
        else:
            material = bytes.fromhex(row['material_hex'])
        actual[row['id']] = hashlib.sha256(material).hexdigest()
        assert actual[row['id']] == row['digest'], row['id']
    for left, right in fixture['equal']:
        assert actual[left] == actual[right], (left, right)
    for left, right in fixture['different']:
        assert actual[left] != actual[right], (left, right)
    assert len(actual) == len(fixture['vectors'])


def test_native_authored_prompt_vectors():
    cases = read(FIXTURES / 'authored-prompts.json')['cases']
    assert len({case['id'] for case in cases}) == len(cases)
    for case in cases:
        assert authored_prompt_outcome(case) == case['expected'], case['id']


def test_static_system_prompt_vectors():
    for case in read(FIXTURES / 'system-prompts.json')['cases']:
        decoded = effective_system_reference(case['system'], 'transform')
        assert decoded == case['effective']
        assert (decoded if decoded.strip() else None) == case['ollama']
        assert (decoded or None) == case['openai']


def _effective_identity(raw):
    """Independent projection of the explicit settings in the fixture."""
    api, sampling = raw['api'], raw['sampling']
    protocol = api['protocol'].lower()
    wire_names = {'temperature': 'temperature', 'top_p': 'top_p',
                  'frequency_penalty': 'frequency_penalty', 'presence_penalty': 'presence_penalty',
                  'stop_sequences': 'stop'}
    if protocol == 'ollama':
        wire_names.update(top_k='top_k', repeat_penalty='repeat_penalty',
                          max_output_tokens='num_predict', context_window_tokens='num_ctx')
    else:
        wire_names['max_output_tokens'] = api['token_limit_parameter']
    wire = {}
    for source_name, wire_name in wire_names.items():
        value = sampling.get(source_name)
        if source_name in sampling['omit_parameters'] or value is None:
            continue
        if source_name == 'stop_sequences':
            if protocol == 'openai' and not value:
                continue
        elif source_name not in ('max_output_tokens', 'context_window_tokens', 'top_k'):
            value = float(value) or 0.0
        wire[wire_name] = value
    system = raw['system'] if raw['system'] and (protocol == 'openai' or raw['system'].strip()) else None
    messages = [] if system is None else [{'role': 'system', 'content': system}]
    messages.append({'role': 'user', 'content': raw['prepared_user']})
    payload = {'model': api['model'], 'messages': messages, 'stream': False}
    if protocol == 'ollama':
        payload['options'] = wire
    else:
        payload.update(wire)
    common = {'stage': 'transform', 'protocol': protocol, 'endpoint': api['endpoint'],
              'content_digest': digest('content', dict(raw['content'], mask_format_version=10))}
    request = dict(common, payload=payload, input_text=raw['input_text'])
    stage = dict(common, model=api['model'], system=system, prompt=raw['prompt'], sampling=wire,
                 source_digest=digest('source', raw['source']))
    return {'request_material': request, 'request_digest': digest('request', request),
            'stage_material': stage, 'stage_digest': digest('stage', stage)}


def test_effective_identity_pairs_and_validation_independence():
    data = read(FIXTURES / 'identity-effective.json')
    actual = {}
    for case in data['cases']:
        raw = case['raw']
        actual[case['id']] = _effective_identity(raw)
        assert actual[case['id']] == data['expectations'][case['expected']], case['id']
        policy = raw['validation']
        allowed = (not policy['enabled'] or not policy['length']['enabled']
                   or len(raw['saved_answer']) <= len(raw['input_text']) * policy['length']['max_ratio']
                   + policy['length']['extra_chars'])
        assert allowed == case['eligible'], case['id']
    for left, right in data['equal']:
        assert actual[left] == actual[right], (left, right)
    for left, right in data['different']:
        assert actual[left]['request_digest'] != actual[right]['request_digest'], (left, right)
        assert actual[left]['stage_digest'] != actual[right]['stage_digest'], (left, right)


def validator_for(schema, definition):
    return ContractValidator({'$defs': schema['$defs'], '$ref': '#/$defs/' + definition})


def test_every_machine_kind_has_a_valid_example_and_negative_shapes(managed_schema):
    examples = read(FIXTURES / 'managed-examples.json')
    validator = ContractValidator(managed_schema)
    defined = {ref['$ref'].split('/')[-1] for ref in managed_schema['oneOf']}
    assert set(examples['documents']) == defined
    for name, document in examples['documents'].items():
        validator.validate(document)
        assert document['kind'] == name
        bad_version = dict(document, schema_version=11)
        assert not validator.is_valid(bad_version), name
        assert not validator.is_valid(dict(document, schema_version=10.0)), name
        unknown = dict(document, unknown_contract_field=True)
        assert not validator.is_valid(unknown), name
        for field in document:
            missing = dict(document)
            del missing[field]
            assert not validator.is_valid(missing), (name, field)
    for document in examples['additional'].values():
        validator.validate(document)


def test_receipts_and_result_status_reject_contradictory_shapes(managed_schema):
    samples = read(FIXTURES / 'managed-examples.json')
    validator = ContractValidator(managed_schema)
    failure = samples['additional']['confirmed-replace-fsync-failure']
    assert failure['execution']['exit_code'] == 8
    assert failure['result']['complete']
    assert failure['files'][0]['outputs'][0]['written']
    assert any(cause['exit_code'] == 8 and cause['error_code'] == 'durability_failed'
               for cause in failure['execution']['causes'])
    invalid = copy.deepcopy(failure)
    invalid['files'][0]['outputs'][0]['written'] = False
    assert not validator.is_valid(invalid)
    invalid = copy.deepcopy(samples['documents']['run_report'])
    invalid['files'][0]['records'][0]['result_source'] = None
    assert not validator.is_valid(invalid)
    invalid = copy.deepcopy(samples['additional']['review-refusal'])
    invalid['plan'] = samples['documents']['review_import_preview']['plan']
    assert not validator.is_valid(invalid)
    historical = samples['additional']['historical-acquisition-unknown']
    validator.validate(historical)
    invalid = copy.deepcopy(historical)
    invalid['records'][0]['run_id'] = 'new-run'
    assert not validator.is_valid(invalid)


def test_toml_value_shapes_and_source_field_map():
    schema = read(CONTRACTS / 'configuration-v10.schema.json')
    Draft202012Validator.check_schema(schema)
    examples = read(FIXTURES / 'configuration-examples.json')
    assert set(examples) == set(schema['$defs'])
    for role, value in examples.items():
        validator = validator_for(schema, role)
        validator.validate(value)
        assert not validator.is_valid(dict(value, schema_version=9))
        assert not validator.is_valid(dict(value, schema_version=10.0))
        assert not validator.is_valid(dict(value, unknown=True))
    for role in ('conductor', 'profile', 'context'):
        validator_for(schema, role).validate({'schema_version': 10})
    assert not validator_for(schema, 'profile').is_valid({
        'schema_version': 10, 'transform': {'api': {'max_attempts': True}}})
    assert not validator_for(schema, 'manifest').is_valid({
        'schema_version': 10, 'jobs': [{'input': 'a.json', 'draft': 'd.json', 'stage': 'refine'}]})
    assert not validator_for(schema, 'context').is_valid({
        'schema_version': 10, 'overrides': [{'key_path': [False], 'slot': 'style', 'text': 'note'}]})
    assert not validator_for(schema, 'context').is_valid({
        'schema_version': 10, 'overrides': [{'key_path': [0.0], 'slot': 'style', 'text': 'note'}]})
    source = read(ROOT / 'tests' / 'fixtures' / 'migration' / 'v1_1_5' / 'configuration-expected.json')
    mapping = read(CONTRACTS / 'configuration-field-map.json')['mappings']
    fields = {(filename, '.'.join([*section['path'], field['key']]))
              for filename in ('llm.toml', 'conductor.toml')
              for section in source['schemas'][filename]['sections'] for field in section['settings']}
    assert {(row['source_file'], row['source_field']) for row in mapping} == fields
    for row in mapping:
        role = 'profile' if row['target_file'] == 'profile.toml' else 'conductor'
        node = schema['$defs'][role]
        for part in row['target_field'].split('.'):
            node = node['properties'][part]
        assert 'default' in node, row


def test_context_migration_examples_match_v10_schema():
    schema = read(CONTRACTS / 'configuration-v10.schema.json')
    validator = validator_for(schema, 'context')
    for case in read(FIXTURES / 'context-cases.json')['cases']:
        assert validator.is_valid(case['target']), case['id']
        rule, = case['target']['rules']
        assert rule.get('pattern', '') == case['effective_pattern']
        assert rule['text'] == case['effective_text']


def test_effect_state_and_receipt_examples(managed_schema):
    for case in read(FIXTURES / 'effect-cases.json')['cases']:
        assert validator_for(managed_schema, case['definition']).is_valid(case['value']) == case['valid'], case['id']
        if case['definition'] == 'migration_journal' and case['valid']:
            receipt = case['value']['commit_receipt']
            if receipt['error_code'] is not None:
                assert any(cause['exit_code'] == 8 and cause['error_code'] == receipt['error_code']
                           and cause['reason_code'] == receipt['reason_code'] for cause in case['value']['causes'])


def test_strict_digest_path_and_preview_message_shapes(managed_schema):
    digest_validator = validator_for(managed_schema, 'digest')
    assert digest_validator.is_valid('a' * 64)
    for invalid in ('a' * 64 + '\n', 'A' * 64, 'a' * 63, 'a' * 65):
        assert not digest_validator.is_valid(invalid)
    path_validator = validator_for(managed_schema, 'key_path')
    for valid in ([], ['0'], [0], ['items', 0]):
        assert path_validator.is_valid(valid)
    for invalid in ([True], [-1], [0.0]):
        assert not path_validator.is_valid(invalid)
    assert not validator_for(managed_schema, 'relative_path').is_valid('input.json\n')
    sample = read(FIXTURES / 'managed-examples.json')['documents']['request_preview']
    validator = validator_for(managed_schema, 'request_preview')
    for protocol in ('ollama', 'openai'):
        document = copy.deepcopy(sample)
        document['protocol'] = protocol
        payload = {'model': 'fixture', 'stream': False, 'messages': [{'role': 'user', 'content': 'text'}]}
        if protocol == 'ollama':
            payload['options'] = {}
        document['payload'] = payload
        assert validator.is_valid(document)
        payload['messages'].insert(0, {'role': 'system', 'content': 'task'})
        assert validator.is_valid(document)
        payload['messages'].reverse()
        assert not validator.is_valid(document)
        payload['messages'] = [{'role': 'system', 'content': 'task'}]
        assert not validator.is_valid(document)


def _catalog_outcome(schema, records, owner, live, lookup, live_override):
    """Check conformance-fixture facts; native lookup is implemented in #53."""
    validator = ContractValidator(schema)
    if any(type(row.get('schema_version')) is not int or row['schema_version'] != 10 for row in records):
        return 'prefix_unsupported_version'
    if not all(validator.is_valid(row) for row in records):
        return 'prefix_invalid_address'
    if not records or records[0]['kind'] != 'request_prefix_catalog':
        return 'prefix_invalid_address'
    if any(row['kind'] == 'request_prefix_catalog' for row in records[1:]):
        return 'prefix_duplicate'
    if records[0]['owner_digest'] != owner:
        return 'prefix_wrong_owner'
    lookup_address = {key: lookup[key] for key in ('relative_path', 'stage', 'key_path')}
    if not validator_for(schema, 'address').is_valid(lookup_address):
        return 'prefix_invalid_address'
    bindings = {}
    prefixes = {}
    for row in records[1:]:
        key = (row['relative_path'], row['stage'])
        if row['kind'] == 'request_prefix_binding':
            if key in bindings:
                return 'prefix_duplicate'
            bindings[key] = row
        else:
            if row['kind'] != 'request_prefix':
                return 'prefix_invalid_address'
            if key not in bindings:
                return 'prefix_missing'
            address = (*key, tuple(row['key_path']))
            if address in prefixes:
                return 'prefix_duplicate'
            if hashlib.sha256(row['prefix'].encode('utf-8')).hexdigest() != row['prefix_digest']:
                return 'prefix_corrupt'
            prefixes[address] = row
    key = (lookup['relative_path'], lookup['stage'])
    address = (*key, tuple(lookup['key_path']))
    if address not in prefixes or key not in bindings:
        return 'prefix_missing'
    values = dict(live[lookup['relative_path']], **(live_override or {}))
    for domain in ('source', 'context', 'glossary', 'content'):
        if bindings[key][domain + '_digest'] != digest(domain, values[domain]):
            return 'prefix_stale'
    return None


def test_catalog_conformance_cases(managed_schema):
    data = read(FIXTURES / 'prefix-catalog.json')
    for catalog in data['catalogs'].values():
        assert catalog['records'][0]['kind'] == 'request_prefix_catalog'
        for record in catalog['records']:
            if record['kind'] == 'request_prefix':
                assert _catalog_outcome(managed_schema, catalog['records'], data['owner_digest'],
                                        catalog['live'], record, None) is None
    assert len(data['negative']) == 25
    for case in data['negative']:
        catalog = data['catalogs'][case['catalog']]
        records = copy.deepcopy(catalog['records'])
        mutation = case['mutation']
        if mutation:
            index = mutation['index']
            if mutation['action'] == 'duplicate':
                records.append(copy.deepcopy(records[index]))
            elif mutation['action'] == 'remove':
                records.pop(index)
            elif mutation['action'] == 'move_to_end':
                records.append(records.pop(index))
            else:
                records[index][mutation['field']] = mutation['value']
        actual = _catalog_outcome(managed_schema, records, case['expected_owner'],
                                  catalog['live'], case['lookup'], case['live_override'])
        assert actual == case['reason_code'], case['id']


def test_catalog_preserves_released_prefix_and_content_evidence():
    catalog = read(FIXTURES / 'prefix-catalog.json')['catalogs']['released_bound']
    source_root = ROOT / 'tests' / 'fixtures' / 'migration'
    inputs = [json.loads(line) for line in IO.read_text_with_retry(
        str(source_root / catalog['source_fixture'])).splitlines()]
    expected = {row['id']: row for row in (json.loads(line) for line in IO.read_text_with_retry(
        str(source_root / catalog['source_expectations'])).splitlines())}
    matches = 0
    for case in inputs:
        if case['variant'] not in ('base', 'changed'):
            continue
        live = catalog['live'][case['relative_path']]
        assert live['content']['include_pattern'] == case['content']['required_content_pattern']
        assert live['content']['protect_pattern'] == case['content']['mask_pattern']
        assert live['glossary'] == case['glossary']
        original = live['source']
        for segment in case['key_path']:
            original = original[segment]
        assert original == (case['original_text'] if case['stage'] == 'refine' else case['input_text'])
        prefix, = [rec['prefix'] for rec in catalog['records'] if rec['kind'] == 'request_prefix'
                   and rec['relative_path'] == case['relative_path'] and rec['stage'] == case['stage']
                   and rec['key_path'] == case['key_path']]
        assert prefix == expected[case['id']]['request']['request_prompt']
        assert prefix + expected[case['id']]['request']['masked_text'] == expected[case['id']]['payload']['messages'][-1]['content']
        matches += 1
    assert matches == 80


def test_normative_sqlite_schema_and_revision_obligations():
    examples = read(FIXTURES / 'managed-examples.json')['documents']
    owner = examples['work_owner']['owner_digest']
    journal = examples['review_undo_journal']
    leaf = journal['before'][0]
    header = journal['headers'][0]['before']
    conn = sqlite3.connect(':memory:')
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.executescript(IO.read_text_with_retry(str(CONTRACTS / 'progress-v10.sql')))
        assert conn.execute('PRAGMA user_version').fetchone()[0] == 10
        conn.execute('INSERT INTO owner VALUES(1,?)', (owner,))
        conn.execute('INSERT INTO file_stage VALUES(?,?,?,?,?)', (
            header['relative_path'], header['stage'], header['source_digest'],
            header['stage_fingerprint'], canonical(header['components'])))
        path = canonical(leaf['key_path'])
        values = (leaf['relative_path'], leaf['stage'], path, leaf['request_key'], leaf['input_digest'],
                  leaf['output_digest'], leaf['value'], 1, leaf['origin'], leaf['input_kind'],
                  None, None, canonical(leaf['fingerprints']))
        conn.execute('INSERT INTO leaf VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', values)
        conn.execute("UPDATE leaf SET value='Corrected', origin='import', revision=1")
        assert conn.execute('SELECT revision FROM leaf').fetchone() == (2,)
        conn.execute('DELETE FROM leaf')
        conn.execute('INSERT INTO leaf VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', values)
        assert conn.execute('SELECT revision FROM leaf').fetchone() == (3,)
        conn.execute('INSERT INTO review_journal VALUES(1,?)', (canonical(journal),))
        registration = ('op', '/fixture/cache', '/fixture/cache/translation_cache.json',
                        'translation', None, 6, '0' * 32, '[]', 1, 1, None, None, 'revoked_pending')
        conn.execute('INSERT INTO cache_write_obligation VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', registration)
        conn.execute('DELETE FROM review_journal')
        assert conn.execute('SELECT confirmed, revoked FROM cache_write_obligation').fetchone() == (1, 1)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute('UPDATE cache_write_obligation SET request_key_version=10')
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE cache_write_obligation SET request_key_version=10, "
                         "request_key=?, operation='transform'", ('0' * 64,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE cache_write_obligation SET resolution='confirmed'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE leaf SET request_key='too short'")
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    finally:
        conn.close()


def test_cache_obligation_contract_examples(managed_schema):
    validator = validator_for(managed_schema, 'cache_obligation')
    cases = read(FIXTURES / 'cache-obligations.json')['cases']
    conn = sqlite3.connect(':memory:')
    try:
        conn.executescript(IO.read_text_with_retry(str(CONTRACTS / 'progress-v10.sql')))
        for case in cases:
            row = case['obligation']
            address = row['address']
            valid = validator.is_valid(row)
            if address['request_key_version'] == 10 and row['revoked']:
                valid = valid and row['revoked_value_digest'] == row['value_digest']
            assert valid == case['valid'], case['id']
            values = (row['operation_id'], address['directory'], address['file_path'], address['operation'],
                      address['cache_schema_version'], address['request_key_version'], address['request_key'],
                      canonical(row['counterparts']), int(row['confirmed']), int(row['revoked']),
                      row['value_digest'], row['revoked_value_digest'], row['resolution'])
            if case['valid']:
                conn.execute('INSERT INTO cache_write_obligation VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', values)
                assert conn.execute('SELECT value_digest,revoked_value_digest,resolution FROM cache_write_obligation').fetchone() == (
                    row['value_digest'], row['revoked_value_digest'], row['resolution'])
                conn.execute('DELETE FROM cache_write_obligation')
            else:
                with pytest.raises(sqlite3.IntegrityError, match='CHECK constraint failed'):
                    conn.execute('INSERT INTO cache_write_obligation VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', values)
    finally:
        conn.close()
