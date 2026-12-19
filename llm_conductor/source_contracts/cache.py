"""Read and classify historical response-cache entries without changing them."""
from __future__ import annotations

import math
from typing import Any

from llm_conductor.exceptions import ProgressError
from llm_conductor.source_contracts.constants_114 import (
    CACHE_KEY_VERSION as V114_KEY_VERSION,
)
from llm_conductor.source_contracts.constants_115 import (
    CACHE_FILENAME_TEMPLATE,
    CACHE_REVIEW_OPERATION,
    CACHE_SECONDS_PER_DAY,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
)
from llm_conductor.source_contracts.constants_115 import (
    CACHE_KEY_VERSION as V115_KEY_VERSION,
)


def cache_filename(operation: str) -> str:
    """Return the physical basename shared by the two source releases."""
    if operation not in (OPERATION_TRANSLATION, OPERATION_VERIFICATION):
        raise ProgressError('unavailable: unsupported source cache operation')
    return CACHE_FILENAME_TEMPLATE.format(operation=operation)


def released_cache_entry(entry: Any, key_version: int, now: float, expiry_days: int) -> dict[str, Any] | None:
    """Interpret the released cache load policy for one well-formed entry.

    The historical loader supplies the current timestamp when only a value is
    stored. Invalid metadata is unavailable for proof. The source mapping is
    never modified.
    """
    if key_version not in (V114_KEY_VERSION, V115_KEY_VERSION):
        return None
    if not isinstance(entry, dict) or entry.get('cache_key_version') != key_version:
        return None
    if 'value' not in entry:
        return None
    stamp = entry.get('timestamp', now)
    if (not isinstance(stamp, (int, float)) or isinstance(stamp, bool) or not math.isfinite(stamp)
            or now - stamp >= expiry_days * CACHE_SECONDS_PER_DAY):
        return None
    return dict(entry, timestamp=stamp)


def decode_released_value(value: Any, original_input: str) -> str | None:
    """Return the released leaf cache decoder's string result, if any."""
    if isinstance(value, (tuple, list)):
        if len(value) >= 2:
            value = value[1]
        else:
            value = value[0] if value else original_input
    return value if isinstance(value, str) else None


def provable_cache_text(entry: Any, key_version: int, now: float, expiry_days: int) -> str | None:
    """Return a transferable string candidate with original timestamp evidence.

    The released migration deliberately refuses imputed timestamps and
    malformed historical tuples. Request and response eligibility proof
    remains the caller's responsibility.
    """
    loaded = released_cache_entry(entry, key_version, now, expiry_days)
    if loaded is None or 'timestamp' not in entry:
        return None
    value = loaded['value']
    if isinstance(value, (list, tuple)) and len(value) < 2:
        return None
    return decode_released_value(value, '')


def owns_review_cache_entry(entry: Any, operation_id: str, *, confirmed: bool) -> bool:
    """Interpret old durable ownership, including confirmation without a marker."""
    return confirmed or (isinstance(entry, dict) and entry.get(CACHE_REVIEW_OPERATION) == operation_id)
