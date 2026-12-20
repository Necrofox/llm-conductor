"""Canonical SHA-256 material shared by native identity domains."""
import hashlib
import json
import math
from typing import Any

from llm_conductor.constants import NATIVE_IDENTITY_VERSION


def canonical_json(value: Any) -> bytes:
    """Serialize a JSON value using the native compact canonical representation."""
    validate_json_value(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                      allow_nan=False).encode('utf-8')


def validate_json_value(value: Any) -> None:
    """Require JSON data that can be represented by native canonical UTF-8."""
    if value is None or type(value) in (bool, int):
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError('JSON numbers must be finite.')
        return
    if type(value) is str:
        value.encode('utf-8')
        return
    if isinstance(value, list):
        for item in value:
            validate_json_value(item)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if type(key) is not str:
                raise TypeError('Canonical JSON object keys must be strings.')
            key.encode('utf-8')
            validate_json_value(item)
        return
    raise TypeError('Canonical identity material must contain JSON values only.')


def domain_digest(domain: str, value: Any) -> str:
    """Hash the domain, identity version and structured material together."""
    return hashlib.sha256(canonical_json([domain, NATIVE_IDENTITY_VERSION, value])).hexdigest()
