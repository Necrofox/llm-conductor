"""Strict, owner-bound native prepared prefix catalog loading and lookup."""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Iterable, Mapping

from llm_conductor.constants import (
    NATIVE_PREFIX_BINDING_KIND,
    NATIVE_PREFIX_CATALOG_KIND,
    NATIVE_PREFIX_DOMAINS,
    NATIVE_PREFIX_KIND,
    NATIVE_SCHEMA_VERSION,
    NATIVE_STAGES,
    SHA256_HEX_LENGTH,
)
from llm_conductor.core.input_snapshot import InputSnapshot, read_input_snapshot
from llm_conductor.core.io import parse_json_with_duplicate_count
from llm_conductor.core.native_identity import validate_json_value
from llm_conductor.core.paths import valid_native_key_path, valid_native_relative_path
from llm_conductor.exceptions import TargetError
from llm_conductor.interfaces import FileOperationsProtocol

_HEADER_FIELDS = frozenset(('kind', 'schema_version', 'owner_digest'))
_ADDRESS_FIELDS = frozenset(('kind', 'schema_version', 'relative_path', 'stage'))
_BINDING_FIELDS = _ADDRESS_FIELDS | {f'{domain}_digest' for domain in NATIVE_PREFIX_DOMAINS}
_PREFIX_FIELDS = _ADDRESS_FIELDS | {'key_path', 'prefix', 'prefix_digest'}
_DIGEST = re.compile(r'[0-9a-f]{' + str(SHA256_HEX_LENGTH) + '}')
StructuralPath = tuple[str | int, ...]
BindingAddress = tuple[str, str]
PrefixAddress = tuple[str, str, StructuralPath]


class PrefixCatalogError(TargetError):
    """Prepared inputs are not usable for the selected work."""

    def __init__(self, code: str, detail: str):
        self.code = code
        super().__init__(f'{code}: {detail}')


def valid_digest(value: Any) -> bool:
    """Whether a value is an exact, full native lowercase SHA-256 digest."""
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _check_version(record: Any, where: str) -> None:
    if not isinstance(record, dict):
        raise PrefixCatalogError('prefix_invalid_address', f'{where}: expected a JSON object.')
    if type(record.get('schema_version')) is not int or record['schema_version'] != NATIVE_SCHEMA_VERSION:
        raise PrefixCatalogError('prefix_unsupported_version', f'{where}: expected schema_version={NATIVE_SCHEMA_VERSION}.')


def _check_shape(record: dict, where: str) -> None:
    kind = record.get('kind')
    if kind == NATIVE_PREFIX_CATALOG_KIND:
        valid = set(record) == _HEADER_FIELDS and valid_digest(record.get('owner_digest'))
    elif kind in (NATIVE_PREFIX_BINDING_KIND, NATIVE_PREFIX_KIND):
        valid = valid_native_relative_path(record.get('relative_path')) and record.get('stage') in NATIVE_STAGES
        if kind == NATIVE_PREFIX_BINDING_KIND:
            valid &= set(record) == _BINDING_FIELDS and all(valid_digest(record.get(f'{domain}_digest'))
                                                          for domain in NATIVE_PREFIX_DOMAINS)
        else:
            valid &= (set(record) == _PREFIX_FIELDS and valid_native_key_path(record.get('key_path')) and
                      isinstance(record.get('prefix'), str) and valid_digest(record.get('prefix_digest')))
    else:
        valid = False
    if not valid:
        raise PrefixCatalogError('prefix_invalid_address', f'{where}: invalid catalog record shape or address.')


@dataclass(frozen=True)
class PrefixCatalog:
    """Immutable index over one fully parsed and verified catalog snapshot."""

    owner_digest: str
    bindings: Mapping[BindingAddress, Mapping[str, str]]
    prefixes: Mapping[PrefixAddress, str]

    def lookup(self, relative_path: str, stage: str, key_path: StructuralPath) -> str:
        """Resolve an exact typed address, including a deliberately empty prefix."""
        if (not valid_native_relative_path(relative_path) or stage not in NATIVE_STAGES or
                not valid_native_key_path(key_path)):
            raise PrefixCatalogError('prefix_invalid_address', 'Invalid prepared request lookup address.')
        try:
            return self.prefixes[(relative_path, stage, key_path)]
        except KeyError as error:
            raise PrefixCatalogError('prefix_missing', f'{relative_path} {stage} {key_path!r}: no prepared prefix.') from error

    def validate_binding(self, relative_path: str, stage: str, live: Mapping[str, str],
                         paths: Iterable[StructuralPath]) -> None:
        """Verify the live dependencies and complete address coverage of a selected stage."""
        if not valid_native_relative_path(relative_path) or stage not in NATIVE_STAGES:
            raise PrefixCatalogError('prefix_invalid_address', 'Invalid prepared request binding address.')
        binding = self.bindings.get((relative_path, stage))
        if binding is None:
            raise PrefixCatalogError('prefix_missing', f'{relative_path} {stage}: no prepared prefix binding.')
        for domain in NATIVE_PREFIX_DOMAINS:
            if binding[f'{domain}_digest'] != live[domain]:
                raise PrefixCatalogError('prefix_stale', f'{relative_path} {stage}: changed {domain}; update prepared inputs.')
        for path in paths:
            self.lookup(relative_path, stage, path)


def parse_prefix_catalog(text: str, owner_digest: str, *, description: str = 'request_prefixes.jsonl') -> PrefixCatalog:
    """Parse every JSONL record, validating shape, ownership, uniqueness and exact prefix bytes."""
    bindings: dict[BindingAddress, Mapping[str, str]] = {}
    prefixes: dict[PrefixAddress, str] = {}
    header_seen = False
    lines = text.split('\n')
    if lines[-1] == '':
        lines.pop()
    for number, line in enumerate(lines, start=1):
        where = f'{description}, line {number}'
        if '\r' in line.removesuffix('\r') or line.endswith('\r') and number == len(lines) and not text.endswith('\n'):
            raise PrefixCatalogError('prefix_invalid_address', f'{where}: expected LF or CRLF record separators.')
        try:
            record, duplicates = parse_json_with_duplicate_count(line)
        except (ValueError, TypeError, RecursionError) as error:
            raise PrefixCatalogError('prefix_invalid_address', f'{where}: invalid JSON record.') from error
        if duplicates:
            raise PrefixCatalogError('prefix_duplicate', f'{where}: duplicate JSON member.')
        _check_version(record, where)
        try:
            validate_json_value(record)
        except (ValueError, TypeError, RecursionError) as error:
            raise PrefixCatalogError('prefix_invalid_address', f'{where}: invalid JSON record.') from error
        _check_shape(record, where)
        kind = record['kind']
        if kind == NATIVE_PREFIX_CATALOG_KIND:
            if header_seen:
                raise PrefixCatalogError('prefix_duplicate', f'{where}: duplicate header.')
            if number != 1:
                raise PrefixCatalogError('prefix_invalid_address', f'{where}: catalog header must be first.')
            if record['owner_digest'] != owner_digest:
                raise PrefixCatalogError('prefix_wrong_owner', f'{where}: work owner does not match.')
            header_seen = True
            continue
        if not header_seen:
            raise PrefixCatalogError('prefix_invalid_address', f'{where}: missing initial catalog header.')
        binding_key = (record['relative_path'], record['stage'])
        if kind == NATIVE_PREFIX_BINDING_KIND:
            if binding_key in bindings:
                raise PrefixCatalogError('prefix_duplicate', f'{where}: duplicate file/stage binding.')
            bindings[binding_key] = MappingProxyType({f'{domain}_digest': record[f'{domain}_digest']
                                                      for domain in NATIVE_PREFIX_DOMAINS})
            continue
        if binding_key not in bindings:
            raise PrefixCatalogError('prefix_missing', f'{where}: prefix has no preceding binding.')
        address = (*binding_key, tuple(record['key_path']))
        if address in prefixes:
            raise PrefixCatalogError('prefix_duplicate', f'{where}: duplicate prefix address.')
        if hashlib.sha256(record['prefix'].encode('utf-8')).hexdigest() != record['prefix_digest']:
            raise PrefixCatalogError('prefix_corrupt', f'{where}: prefix digest does not match.')
        prefixes[address] = record['prefix']
    if not header_seen:
        raise PrefixCatalogError('prefix_invalid_address', f'{description}: missing initial catalog header.')
    return PrefixCatalog(owner_digest, MappingProxyType(bindings), MappingProxyType(prefixes))


def read_prefix_snapshot(path: str, file_ops: FileOperationsProtocol) -> InputSnapshot:
    """Read the active catalog with catalog-specific input failure diagnostics."""
    if not os.path.lexists(path):
        raise PrefixCatalogError('prefix_missing', f'{path}: prepared prefix catalog is missing.')
    try:
        return read_input_snapshot(path, file_ops)
    except TargetError as error:
        raise PrefixCatalogError('prefix_corrupt', f'{path}: unable to read the UTF-8 catalog.') from error


def load_prefix_catalog(path: str, owner_digest: str, file_ops: FileOperationsProtocol, *,
                        snapshot: InputSnapshot | None = None) -> PrefixCatalog:
    """Parse the exact bytes of the active catalog snapshot."""
    captured = read_prefix_snapshot(path, file_ops) if snapshot is None else snapshot
    try:
        text = captured.text()
    except UnicodeDecodeError as error:
        raise PrefixCatalogError('prefix_corrupt', f'{path}: unable to read the UTF-8 catalog.') from error
    return parse_prefix_catalog(text, owner_digest, description=path)
