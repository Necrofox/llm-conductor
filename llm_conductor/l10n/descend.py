# -*- coding: utf-8 -*-
"""JSON descent shared by processing and the read-only resume audit."""
from typing import Any


def original_child(original: Any, segment: Any, *, is_verification: bool) -> Any:
    """
    Matching original node for one child.

    Translation does not thread the English source into child leaves.
    Verification does, when the parent shape still lines up.
    """
    if not is_verification:
        return None
    if isinstance(segment, str) and isinstance(original, dict):
        return original.get(segment)
    if type(segment) is int and isinstance(original, list) and 0 <= segment < len(original):
        return original[segment]
    return None
