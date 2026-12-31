# -*- coding: utf-8 -*-
"""
Sanity checks of a model reply, run once per leaf before it is cached.

validate_model_reply() is a pure function (no state, no I/O) - the same
style as mask_tags()/build_glossary_string() rather than a class, since
there is nothing to encapsulate between calls.
"""
import re
import unicodedata
from collections import Counter
from typing import TYPE_CHECKING, Dict, List, NamedTuple, Optional, Set, Tuple

from llm_conductor.constants import (
    VALIDATION_REASON_FABRICATED_TAG,
    VALIDATION_REASON_FOREIGN_SCRIPT,
    VALIDATION_REASON_INVALID_TAG_NESTING,
    VALIDATION_REASON_NEWLINE_IN_REPLY,
    VALIDATION_REASON_RESPONSE_TOO_LONG,
    VALIDATION_REASON_TAG_MARKER_MISMATCH,
    VALIDATION_REASON_UNEXPECTED_LATIN,
)
from llm_conductor.l10n.content import ContentRules
from llm_conductor.utils import mask_tags

if TYPE_CHECKING:
    from llm_conductor.interfaces import ContentRulesProtocol, ProcessorConfigProtocol
    from llm_conductor.l10n.tag_nesting import TagNestingRules

# Unicode general-category prefixes always allowed regardless of script:
# punctuation, symbol (incl. emoji), number, separator (whitespace), control.
_COMMON_CATEGORY_PREFIXES = ('P', 'S', 'N', 'Z', 'C')

# Map [validation].allowed_scripts names to unicodedata.name() prefixes.
# Matching is prefix + space/hyphen (or exact name), so LATIN does not
# match a hypothetical LATINIZED… token. No third-party regex / \p{}.
_SCRIPT_NAME_PREFIXES: Dict[str, Tuple[str, ...]] = {
    'latin': ('LATIN',),
    'cyrillic': ('CYRILLIC',),
    'greek': ('GREEK',),
    'arabic': ('ARABIC',),
    'hebrew': ('HEBREW',),
    'thai': ('THAI',),
    'cjk': ('CJK', 'HIRAGANA', 'KATAKANA', 'HANGUL'),
}


class ReplyValidationResult(NamedTuple):
    """
    Outcome of validate_model_reply().

    reason is set only when accepted is False. warning is set only on a
    non-rejecting finding (currently: Latin text under the 'warn' policy)
    for the caller to log without discarding the reply. detail carries a
    structured supplement for some rejection reasons (currently:
    tag_marker_mismatch missing/extra/duplicated lists).
    """

    accepted: bool
    reason: Optional[str]
    warning: Optional[str]
    detail: Optional[str] = None


def _name_matches_prefix(name: str, prefix: str) -> bool:
    """True if a Unicode character name belongs to the given script prefix."""
    return name == prefix or name.startswith((prefix + ' ', prefix + '-'))


def _script_of(char: str) -> Optional[str]:
    """
    Return the allowed_scripts name for char, or None if unclassified.

    Args:
        char: A single character.

    Returns:
        One of the keys of _SCRIPT_NAME_PREFIXES, or None.
    """
    name = unicodedata.name(char, '')
    if not name:
        return None
    for script, prefixes in _SCRIPT_NAME_PREFIXES.items():
        if any(_name_matches_prefix(name, prefix) for prefix in prefixes):
            return script
    return None


def _classify_char(
    char: str,
    original_value: str,
    glossary_text: str,
    allowed_scripts: Set[str],
) -> str:
    """
    Classify one character of a reply for the foreign-script/Latin check.

    Args:
        char: Character to classify.
        original_value: Source of the leaf - a character already present
            there (a proper noun, a brand name) is never flagged.
        glossary_text: Concatenation of every glossary translation - a
            character fixed there (e.g. {"Arasaka": "Arasaka"}) is allowed.
        allowed_scripts: Writing systems listed in llm.toml
            [validation].allowed_scripts.

    Returns:
        'common' (always allowed), 'latin' (allowed, but reported
        separately for the soft policy check when latin is not in
        allowed_scripts), or 'foreign' (never allowed).
    """
    if char.isspace() or char in original_value or char in glossary_text:
        return 'common'
    if unicodedata.category(char)[0] in _COMMON_CATEGORY_PREFIXES:
        return 'common'
    script = _script_of(char)
    if script is not None and script in allowed_scripts:
        return 'common'
    if script == 'latin':
        return 'latin'
    return 'foreign'


def _format_marker_group(name: str, markers: List[str]) -> str:
    """Format one marker group for a tag_marker_mismatch detail string."""
    return f"{name}={', '.join(markers)}"


def _marker_mismatch_detail(
    masked_reply: str,
    tag_map: Dict[str, str],
    missing_markers: List[str],
    orphaned_markers: List[str],
) -> Optional[str]:
    """
    Build a compact missing/duplicated/extra detail, or None if all match.

    Duplicated means an expected tag_map marker appears more than once in
    the masked reply (mask_tags() emits each marker once). Extra is the
    orphaned [Tn]-shaped text left after unmasking.
    """
    missing = list(missing_markers)
    duplicated = [marker for marker in tag_map if masked_reply.count(marker) > 1]
    extra = list(orphaned_markers)

    parts: List[str] = []
    if missing:
        parts.append(_format_marker_group('missing', missing))
    if duplicated:
        parts.append(_format_marker_group('duplicated', duplicated))
    if extra:
        parts.append(_format_marker_group('extra', extra))
    return '; '.join(parts) if parts else None


def _restored_fragment_spans(masked_reply: str, tag_map: Dict[str, str]) -> List[Tuple[int, int]]:
    """Locate and merge marker-restored regions in the unmasked reply."""
    if not tag_map:
        return []
    spans: List[Tuple[int, int]] = []
    offset = 0
    for match in re.finditer('|'.join(re.escape(marker) for marker in tag_map), masked_reply):
        fragment = tag_map[match.group()]
        start = match.start() + offset
        end = start + len(fragment)
        if spans and spans[-1][1] == start:
            spans[-1] = (spans[-1][0], end)
        else:
            spans.append((start, end))
        offset += len(fragment) - len(match.group())
    return spans


def _has_fabricated_fragments(
        masked_reply: str, unmasked_reply: str, tag_map: Dict[str, str],
        rules: 'ContentRulesProtocol',
) -> bool:
    """Reject protected matches containing text written outside real markers.

    Marker multiplicity is checked first by the caller. A restored fragment
    stays trusted even when translation changes its regex context. Conversely,
    a literal model insertion cannot stand in for a relocated marker.
    """
    restored = _restored_fragment_spans(masked_reply, tag_map)
    index = 0
    for start, end in rules.protected_spans(unmasked_reply):
        while index < len(restored) and restored[index][1] <= start:
            index += 1
        if index == len(restored) or restored[index][0] > start or restored[index][1] < end:
            return True
    return False


def mask_review_answer(source: str, answer: str, rules: 'ContentRulesProtocol') -> Tuple[str, Dict[str, str]]:
    """Mask exact source fragments in a restored human answer, allowing reordering.

    Source regex context selects the protected values once. Matching those
    values literally in the answer preserves anchors and lookarounds even
    when the surrounding translation changes. Longest values match first;
    missing, extra, or ambiguous overlapping occurrences are rejected.

    Args:
        source: Peeled original request text.
        answer: Peeled restored answer, without generated model markers.
        rules: Active profile's protected-fragment policy.

    Returns:
        Masked answer and its own collision-free marker map.

    Raises:
        ValueError: Exact protected values and counts cannot be preserved.
    """
    fragments = rules.protected_fragments(source)
    pattern = '|'.join(re.escape(value) for value in sorted(set(fragments), key=lambda value: (-len(value), value)))
    masked, tag_map = mask_tags(answer, ContentRules(mask_pattern=pattern))
    if (Counter(tag_map.values()) != Counter(fragments)
            or _has_fabricated_fragments(masked, answer, tag_map, rules)):
        raise ValueError("protected fragments changed or overlap ambiguously")
    return masked, tag_map


def validate_model_reply(
    original_value: str,
    masked_reply: str,
    unmasked_reply: str,
    tag_map: Dict[str, str],
    missing_markers: List[str],
    orphaned_markers: List[str],
    glossary: dict,
    config: 'ProcessorConfigProtocol',
    *,
    allowed_scripts: Optional[Tuple[str, ...]] = None,
    content_rules: Optional['ContentRulesProtocol'] = None,
    tag_nesting: Optional['TagNestingRules'] = None,
) -> ReplyValidationResult:
    """
    Run the sanity checks of [validation] on one accepted model reply.

    Order matters: the first violation found is the rejection reason. The
    caller (RecursiveProcessor._process_leaf) only calls this once the
    transport/parsing layer (call_model_api) already reports success - it
    decides whether a bad reply is cached or discarded.

    Args:
        original_value: Unmasked source of the leaf.
        masked_reply: Model's raw reply, still carrying [Tn] markers.
            Literal newlines are rejected when selected by the active
            protected-fragment rule (as they are by default).
        unmasked_reply: masked_reply after unmask_tags().
        tag_map: Marker -> original tag, as returned by mask_tags().
        missing_markers: Markers unmask_tags() could not find in the reply.
        orphaned_markers: [Tn]-shaped text left after unmasking.
        glossary: Glossary {term: translation}; translations are allowed
            Latin text even when absent from original_value.
        config: Supplies [validation] thresholds, policy, and
            the default allowed_scripts.
        allowed_scripts: Writing systems allowed by the active profile.
        content_rules: Active profile rules; defaults to config.processing.
        tag_nesting: Active nesting policy after checking the stage input.

    Returns:
        A ReplyValidationResult.
    """
    rules = content_rules if content_rules is not None else config.processing
    issue = check_raw_fragments(masked_reply, unmasked_reply, tag_map, missing_markers, orphaned_markers, rules)
    if issue is not None:
        return issue
    policy = config.validation
    return check_restored_text(
        original_value, unmasked_reply, tag_nesting,
        policy.max_length_ratio * len(original_value) + policy.max_length_slack,
        policy.allowed_scripts if allowed_scripts is None else allowed_scripts,
        policy.latin_text_policy, ''.join(str(t) for t in glossary.values()) if glossary else '',
    )


def has_protected_newline(reply: str, rules: 'ContentRulesProtocol') -> bool:
    """Detect protected line feeds before any boundary whitespace is removed."""
    return '\n' in reply and any('\n' in fragment for fragment in rules.protected_fragments(reply))


def check_raw_fragments(masked_reply: str, unmasked_reply: str, tag_map: Dict[str, str],
                        missing_markers: List[str], orphaned_markers: List[str],
                        rules: 'ContentRulesProtocol') -> Optional[ReplyValidationResult]:
    """Return the first raw marker violation, or None for a faithful restoration."""
    if has_protected_newline(masked_reply, rules):
        return ReplyValidationResult(False, VALIDATION_REASON_NEWLINE_IN_REPLY, None)

    marker_detail = _marker_mismatch_detail(
        masked_reply, tag_map, missing_markers, orphaned_markers,
    )
    if marker_detail is not None:
        return ReplyValidationResult(
            False, VALIDATION_REASON_TAG_MARKER_MISMATCH, None, marker_detail,
        )

    if _has_fabricated_fragments(masked_reply, unmasked_reply, tag_map, rules):
        return ReplyValidationResult(False, VALIDATION_REASON_FABRICATED_TAG, None)

    return None


def check_restored_text(original_value: str, unmasked_reply: str, tag_nesting: Optional['TagNestingRules'],
                        max_allowed_length: Optional[float], allowed_scripts: Optional[Tuple[str, ...]],
                        latin_policy: str, glossary_text: str) -> ReplyValidationResult:
    """Apply active checks in order, using None for each disabled group."""
    if tag_nesting is not None and (problem := tag_nesting.problem(unmasked_reply)) is not None:
        return ReplyValidationResult(False, VALIDATION_REASON_INVALID_TAG_NESTING, None, problem)

    if max_allowed_length is not None and len(unmasked_reply) > max_allowed_length:
        return ReplyValidationResult(False, VALIDATION_REASON_RESPONSE_TOO_LONG, None)

    if allowed_scripts is None:
        return ReplyValidationResult(True, None, None)
    scripts = set(allowed_scripts)
    foreign_chars = set()
    latin_chars = set()
    for char in unmasked_reply:
        classification = _classify_char(char, original_value, glossary_text, scripts)
        if classification == 'foreign':
            foreign_chars.add(char)
        elif classification == 'latin':
            latin_chars.add(char)

    if foreign_chars:
        return ReplyValidationResult(False, VALIDATION_REASON_FOREIGN_SCRIPT, None)

    if latin_chars:
        if latin_policy == 'reject':
            return ReplyValidationResult(False, VALIDATION_REASON_UNEXPECTED_LATIN, None)
        warning = (
            f"reply contains Latin text absent from the source and the glossary: "
            f"{''.join(sorted(latin_chars))!r}"
        )
        return ReplyValidationResult(True, None, warning)

    return ReplyValidationResult(True, None, None)
