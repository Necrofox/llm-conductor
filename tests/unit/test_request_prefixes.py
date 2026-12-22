"""Production catalog reader against the frozen v10 catalog vectors."""
import copy
import hashlib
import json
from pathlib import Path

import pytest

from llm_conductor.core.io import FileOperations
from llm_conductor.core.native_identity import domain_digest
from llm_conductor.core.request_prefixes import (
    PrefixCatalogError,
    load_prefix_catalog,
    parse_prefix_catalog,
)

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures' / 'contracts' / 'v10' / 'prefix-catalog.json'
DATA = json.loads(FIXTURE.read_text(encoding='utf-8'))


def jsonl(records):
    return ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in records)


def live_digests(values):
    return {domain: domain_digest(domain, value) for domain, value in values.items()}


def assert_lookup(catalog, lookup, live):
    path = tuple(lookup['key_path'])
    result = catalog.lookup(lookup['relative_path'], lookup['stage'], path)
    catalog.validate_binding(lookup['relative_path'], lookup['stage'], live_digests(live), (path,))
    return result


@pytest.mark.parametrize('name', DATA['catalogs'])
def test_frozen_catalog_records(name, tmp_path):
    vector = DATA['catalogs'][name]
    path = tmp_path / 'request_prefixes.jsonl'
    path.write_text(jsonl(vector['records']), encoding='utf-8')
    catalog = load_prefix_catalog(str(path), DATA['owner_digest'], FileOperations())
    for row in vector['records']:
        if row['kind'] == 'request_prefix':
            assert assert_lookup(catalog, row, vector['live'][row['relative_path']]) == row['prefix']


@pytest.mark.parametrize('case', DATA['negative'], ids=lambda row: row['id'])
def test_frozen_catalog_negative(case):
    vector = DATA['catalogs'][case['catalog']]
    records = copy.deepcopy(vector['records'])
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
    with pytest.raises(PrefixCatalogError) as error:
        catalog = parse_prefix_catalog(jsonl(records), case['expected_owner'])
        lookup = case['lookup']
        live = {**vector['live'].get(lookup['relative_path'], {}), **(case['live_override'] or {})}
        assert_lookup(catalog, lookup, live)
    assert error.value.code == case['reason_code']


@pytest.mark.parametrize('prefix', ['', ' literal {{TEXT}}\r\n{#CONTEXT}\u2028\u2029 '])
def test_prefix_values_roundtrip(prefix, tmp_path):
    records = copy.deepcopy(DATA['catalogs']['base']['records'])
    row = next(row for row in records if row['kind'] == 'request_prefix')
    row['prefix'] = prefix
    row['prefix_digest'] = hashlib.sha256(prefix.encode('utf-8')).hexdigest()
    path = tmp_path / 'request_prefixes.jsonl'
    path.write_bytes(jsonl(records).replace('\n', '\r\n').encode('utf-8'))
    catalog = load_prefix_catalog(str(path), DATA['owner_digest'], FileOperations())
    assert catalog.lookup(row['relative_path'], row['stage'], tuple(row['key_path'])) == prefix


@pytest.mark.parametrize('extra,code', [
    ('\n', 'prefix_invalid_address'),
    ('{"schema_version":10,"schema_version":10}\n', 'prefix_duplicate'),
    ('{"schema_version":10,"kind":"request_prefix","prefix":"\\ud800"}\n', 'prefix_invalid_address'),
    ('[]\n', 'prefix_invalid_address'),
])
def test_invalid_unused_record_rejected(extra, code):
    text = jsonl(DATA['catalogs']['base']['records']) + extra
    with pytest.raises(PrefixCatalogError) as error:
        parse_prefix_catalog(text, DATA['owner_digest'])
    assert error.value.code == code


def test_later_missing_address_is_not_a_partial_success():
    vector = DATA['catalogs']['base']
    catalog = parse_prefix_catalog(jsonl(vector['records']), DATA['owner_digest'])
    row = next(item for item in vector['records'] if item['kind'] == 'request_prefix')
    with pytest.raises(PrefixCatalogError, match='prefix_missing'):
        catalog.validate_binding(row['relative_path'], row['stage'], live_digests(vector['live'][row['relative_path']]),
                                 (tuple(row['key_path']), ('not-covered',)))


@pytest.mark.parametrize('data,code', [
    (jsonl(DATA['catalogs']['base']['records']).replace('\n', '\r').encode('utf-8'), 'prefix_invalid_address'),
    (b'{"schema_version":11,"kind":"request_prefix_catalog","owner_digest":"\\ud800"}\n',
     'prefix_unsupported_version'),
    (b'\xff', 'prefix_corrupt'),
], ids=['bare-cr', 'unsupported-version', 'invalid-utf8'])
def test_file_loader_preserves_strict_line_endings_and_version_precedence(tmp_path, data, code):
    path = tmp_path / 'request_prefixes.jsonl'
    path.write_bytes(data)
    with pytest.raises(PrefixCatalogError) as error:
        load_prefix_catalog(str(path), DATA['owner_digest'], FileOperations())
    assert error.value.code == code
