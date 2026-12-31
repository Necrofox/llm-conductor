"""Released v1.1.5 masking and boundary whitespace semantics, isolated for explicit migration."""

import itertools
import re
import string
from typing import TYPE_CHECKING, Dict, Iterator, List, NamedTuple, Optional, Tuple

from llm_conductor.source_contracts.constants_115 import DEFAULT_MARKER_PREFIX
from llm_conductor.source_contracts.content import DEFAULT_CONTENT_RULES

if TYPE_CHECKING:
    from llm_conductor.source_contracts.interfaces import (
        ContentRulesProtocol,
        MaskingConfigProtocol,
    )

def split_boundary_whitespace(text: str) -> Tuple[str, str, str]:
    """
    Split leading and trailing whitespace from a leaf for peel/restore.

    The processor peels ``core`` before the model call and restores
    ``prefix`` / ``suffix`` on the accepted reply so api_client's reply
    ``strip()`` cannot eat significant outer spaces from the leaf.

    Args:
        text: Full leaf string.

    Returns:
        ``(prefix, core, suffix)`` where ``prefix + core + suffix == text``.
    """
    without_leading = text.lstrip()
    prefix = text[: len(text) - len(without_leading)]
    core = without_leading.rstrip()
    suffix = without_leading[len(core) :]
    return prefix, core, suffix


def is_format_only_leaf(text: str) -> bool:
    """
    True when a leaf has no letters outside markup / placeholders / whitespace.

    Uses the default content policy (Unicode letters outside protected
    fragments). The processor uses its configured content policy instead.
    Pure whitespace is false here so the blank-skip branch owns that case.

    Args:
        text: Full leaf string.

    Returns:
        Whether the leaf is markup / placeholder / punctuation only.
    """
    core = text.strip()
    if not core:
        return False
    return not DEFAULT_CONTENT_RULES.accepts(core)


def _marker_prefix_candidates() -> Iterator[str]:
    """
    Yield letter prefixes to try for a collision-free tag marker.

    DEFAULT_MARKER_PREFIX ("T") first, then every other single uppercase
    letter, then two-letter combinations, and so on - growing without bound,
    though a finite source text can only contain finitely many distinct
    bracket-letter-digit substrings, so a real string never needs more than
    a handful of candidates.
    """
    yield DEFAULT_MARKER_PREFIX
    length = 1
    while True:
        for combo in itertools.product(string.ascii_uppercase, repeat=length):
            prefix = ''.join(combo)
            if prefix != DEFAULT_MARKER_PREFIX:
                yield prefix
        length += 1


def _select_marker_prefix(text: str) -> str:
    """
    Pick a marker prefix with no literal "[<prefix><digits>]" already in text.

    Needed because mask_tags() markers are plain substitutions: a literal
    "[T1]" already present in the source text is indistinguishable from a
    generated marker and would be corrupted by unmask_tags().

    Args:
        text: Source text about to be masked.

    Returns:
        A prefix guaranteed not to collide with text.
    """
    for prefix in _marker_prefix_candidates():
        if not re.search(r'\[' + re.escape(prefix) + r'\d+\]', text):
            return prefix
    raise AssertionError(  # pragma: no cover - unreachable, see docstring above
        "No collision-free marker prefix found; this should never happen for finite text"
    )


def mask_tags(text: str, rules: Optional['ContentRulesProtocol'] = None) -> Tuple[str, Dict[str, str]]:
    """
    Mask formatting tags so a model call cannot alter them.

    By default replaces the following with temporary "[<prefix><n>]" markers:
    - {0}, {1}, ... (placeholders)
    - <tag>, </tag> (HTML/XML tags)
    - \\n (newlines)

    The marker prefix defaults to "T" but switches to a collision-free one
    (see _select_marker_prefix()) if the text already contains a literal
    "[T<digits>]"-shaped substring, so that unmask_tags() cannot confuse a
    generated marker with text that was already there. Skipped entirely
    when there is nothing to mask, so most leaves pay no cost.

    Args:
        text: Source text.
        rules: Active content policy; omitted uses the standard tag rule.

    Returns:
        Tuple (masked_text, tag_map), tag_map mapping each marker to the
        original tag it replaced.
    """
    spans = (rules or DEFAULT_CONTENT_RULES).protected_spans(text)
    if not spans:
        return text, {}

    prefix = _select_marker_prefix(text)
    tag_map: Dict[str, str] = {}
    parts: List[str] = []
    previous = 0
    for counter, (start, end) in enumerate(spans):
        original = text[start:end]
        marker = f"[{prefix}{counter}]"
        tag_map[marker] = original
        parts.extend((text[previous:start], marker))
        previous = end
    parts.append(text[previous:])
    masked_text = ''.join(parts)
    return masked_text, tag_map

class UnmaskResult(NamedTuple):
    """
    Result of unmask_tags().

    missing_markers and orphaned_markers are always populated (not only in
    debug mode), since the content validator (llm_conductor/l10n/validation.py) needs
    them regardless of the log level; the warnings logged from them stay
    gated on is_debug_mode to avoid noise in normal runs.
    """

    text: str
    missing_markers: List[str]
    orphaned_markers: List[str]


def unmask_tags(
        masked_text: str, tag_map: Dict[str, str], config: 'MaskingConfigProtocol',
        *, rules: Optional['ContentRulesProtocol'] = None,
) -> UnmaskResult:
    """
    Restore the original tags in a model reply.

    Markers missing from the reply (the model dropped them) and markers left
    after the replacement (the model invented them) are always returned to
    the caller; a warning is logged for them in debug mode only. Processing
    is never interrupted here - rejecting the reply is the caller's call.

    Args:
        masked_text: Reply carrying "[<prefix><n>]" markers.
        tag_map: Marker -> original tag, as returned by mask_tags(). The
            marker prefix (default "T") is read back from an existing key;
            an empty tag_map falls back to DEFAULT_MARKER_PREFIX.
        config: Supplies the logger, the debug flag and max_error_display.
        rules: Active profile rules; defaults to config.processing.

    Returns:
        An UnmaskResult with the original tags restored.
    """
    limit = config.max_error_display

    missing_markers = [marker for marker in tag_map if marker not in masked_text]
    if missing_markers and config.is_debug_mode:
        config.logger.warning(
            f"Unmasking: {len(missing_markers)} marker(s) not found in text: {', '.join(missing_markers[:limit])}"
            f"{'...' if len(missing_markers) > limit else ''}. Tags may have been lost during processing.")

    # Longest first; '[T1]' is no prefix of '[T10]' thanks to the bracket,
    # so the order is harmless rather than protective.
    sorted_markers = sorted(tag_map.keys(), key=len, reverse=True)

    result = masked_text
    for marker in sorted_markers:
        result = result.replace(marker, tag_map[marker])

    if tag_map:
        prefix_match = re.match(r'\[([A-Za-z]+)\d+\]', next(iter(tag_map)))
        prefix = prefix_match.group(1) if prefix_match else DEFAULT_MARKER_PREFIX
    else:
        prefix = DEFAULT_MARKER_PREFIX

    orphaned_markers = (
        re.findall(r'\[' + re.escape(prefix) + r'\d+\]', result)
        if tag_map or (rules if rules is not None else config.processing).mask_pattern else []
    )
    if orphaned_markers and config.is_debug_mode:
        config.logger.warning(
            f"Unmasking: found {len(orphaned_markers)} orphaned marker(s) not in tag_map: "
            f"{', '.join(orphaned_markers[:limit])}"
            f"{'...' if len(orphaned_markers) > limit else ''}")

    return UnmaskResult(result, missing_markers, orphaned_markers)
