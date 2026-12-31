"""Lossless TOML value formatting shared by init and configuration migration."""
import json
import math
import tomllib
from typing import Any, Mapping

from llm_conductor.exceptions import ConfigValidationError

_LITERAL_DELIMITER = "'''"
_DEL = "\x7f"


def format_toml_value(value: Any) -> str:
    """
    Render a scalar or a list as a TOML value.

    Strings become basic (double-quoted) strings: JSON escapes are a subset
    of TOML ones, and DEL, which JSON leaves raw but TOML forbids, is
    escaped separately.

    Args:
        value: bool, int, float, str, or a list/tuple of those.

    Returns:
        The TOML representation.

    Raises:
        TypeError: For any other type (tables are rendered by the caller).
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "nan"
        if math.isinf(value):
            return "inf" if value > 0 else "-inf"
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace(_DEL, "\\u007f")
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(format_toml_value(item) for item in value) + "]"
    raise TypeError(f"Cannot render {type(value).__name__} as a TOML value")


def format_toml_multiline(value: str) -> str:
    """
    Render a string as a multi-line literal, kept byte for byte without escaping.

    Falls back to a basic string when a literal cannot hold the text
    (it contains ''' or control characters other than newline and tab, or
    ends with a quote that would merge with the closing delimiter).

    Args:
        value: The string.

    Returns:
        The TOML representation.
    """
    has_control = any((ch < " " or ch == _DEL) and ch not in "\n\t" for ch in value)
    if _LITERAL_DELIMITER in value or has_control or value.endswith("'"):
        return format_toml_value(value)
    # The newline right after the opening delimiter is trimmed by TOML parsers.
    return f"{_LITERAL_DELIMITER}\n{value}{_LITERAL_DELIMITER}"


def render_document(document: Mapping[str, Any]) -> str:
    """Render scalar tables and table arrays without changing any TOML values."""
    lines: list[str] = []

    def table(node: Mapping[str, Any], path: tuple[str, ...], array: bool = False) -> None:
        if path:
            name = '.'.join(format_toml_value(part) for part in path)
            lines.append(f'[[{name}]]' if array else f'[{name}]')
        for key, value in node.items():
            if not isinstance(value, dict) and not (isinstance(value, list) and value and isinstance(value[0], dict)):
                lines.append(f'{format_toml_value(key)} = {format_toml_value(value)}')
        lines.append('')
        for key, value in node.items():
            if isinstance(value, dict):
                table(value, (*path, key))
            elif isinstance(value, list) and value and isinstance(value[0], dict):
                for item in value:
                    table(item, (*path, key), True)
    table(document, ())
    return '\n'.join(lines)


def _same_value(left: Any, right: Any) -> bool:
    # Python equality alone accepts true == 1 == 1.0, including in arrays.
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_value(value, right[key]) for key, value in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_value(a, b) for a, b in zip(left, right))
    if isinstance(left, float):
        return math.isfinite(left) and left.hex() == right.hex()
    return bool(left == right)


def serialize_document(document: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
    """Verify the exact UTF-8 bytes prepared for installation.

    Args:
        document: Projected TOML tables with concrete lists and finite scalars.

    Returns:
        The bytes and their independently parsed, type-checked values.

    Raises:
        ConfigValidationError: The representation is invalid or lossy.
    """
    try:
        data = render_document(document).encode('utf-8')
        parsed = tomllib.loads(data.decode('utf-8'))
    except (ValueError, OverflowError, TypeError, RecursionError):
        raise ConfigValidationError('Cannot serialize projected TOML settings.') from None
    if not _same_value(document, parsed):
        raise ConfigValidationError('TOML serialization changed settings.')
    return data, parsed
