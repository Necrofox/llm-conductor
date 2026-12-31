"""Recipient-specific validation for raw replies and restored answers."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, TypeGuard

from llm_conductor.constants import (
    NATIVE_INVALID_ANSWER,
    VALIDATION_REASON_FABRICATED_TAG,
    VALIDATION_REASON_NEWLINE_IN_REPLY,
    VALIDATION_REASON_UNEXPECTED_LATIN,
)
from llm_conductor.interfaces import ContentRulesProtocol
from llm_conductor.l10n.native_request import NativeGlossary, NativeLeafRequest
from llm_conductor.l10n.tag_nesting import TagNestingRules
from llm_conductor.l10n.validation import (
    ReplyValidationResult,
    check_raw_fragments,
    check_restored_text,
    has_protected_newline,
    mask_review_answer,
)
from llm_conductor.utils import restore_markers

_ACCEPT = ReplyValidationResult(True, None, None)
_INVALID = ReplyValidationResult(False, NATIVE_INVALID_ANSWER, None)


def valid_answer_text(value: object) -> TypeGuard[str]:
    """Require a string representable in the native UTF-8 result format."""
    if type(value) is not str:
        return False
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        return False
    return True


@dataclass(frozen=True)
class ResponsePolicy:
    """Resolved profile checks and the full glossary shared by its leaves."""

    rules: ContentRulesProtocol = field(repr=False)
    enabled: bool
    length: tuple[float, int] | None
    scripts: tuple[str, ...] | None
    latin_policy: str
    nesting: TagNestingRules | None
    glossary_text: str = field(repr=False)

    @classmethod
    def resolve(cls, validation: Mapping[str, Any], rules: ContentRulesProtocol,
                glossary: NativeGlossary) -> ResponsePolicy:
        """Bind resolved profile settings once, independently of prompt selection."""
        length, scripts, tags = validation['length'], validation['scripts'], validation['tag_nesting']
        return cls(rules, validation['enabled'],
                   (length['max_ratio'], length['extra_chars']) if length['enabled'] else None,
                   tuple(scripts['allowed']) if scripts['enabled'] else None, scripts['latin_policy'],
                   TagNestingRules(frozenset(tags['void_tags'])) if tags['enabled'] else None,
                   ''.join(value for _, value, _ in glossary.entries) if scripts['enabled'] else '')


@dataclass(frozen=True)
class AnswerCheck:
    """A checked leaf value and the first rejection or warning."""

    value: str | None = field(repr=False)
    result: ReplyValidationResult


@dataclass(frozen=True)
class LeafValidator:
    """Validate candidates against the same stage input and effective policy."""

    request: NativeLeafRequest = field(repr=False)
    policy: ResponsePolicy = field(repr=False)
    input_problem: str | None = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.request.content_identity != self.policy.rules.identity:
            raise ValueError('Content policy does not match the prepared request.')
        nesting = self.policy.nesting if self.policy.enabled else None
        object.__setattr__(self, 'input_problem', nesting.problem(self.request.core) if nesting else None)

    def raw(self, reply: object) -> AnswerCheck:
        """Restore model markers exactly once after a successful transport parse."""
        if not valid_answer_text(reply) or not reply.strip():
            return AnswerCheck(None, _INVALID)
        if self.policy.enabled and has_protected_newline(reply, self.policy.rules):
            return AnswerCheck(None, ReplyValidationResult(False, VALIDATION_REASON_NEWLINE_IN_REPLY, None))
        reply = reply.strip()
        request = self.request
        markers = dict(request.tag_map)
        restored = restore_markers(reply, markers, bool(self.policy.rules.mask_pattern))
        if self.policy.enabled:
            issue = check_raw_fragments(reply, restored.text, markers, restored.missing_markers,
                                        restored.orphaned_markers, self.policy.rules)
            if issue is not None:
                return AnswerCheck(None, issue._replace(detail=None))
        # Acceptance must be reproducible without the wire marker map.
        return self.saved(request.prefix + restored.text + request.suffix)

    def saved(self, value: object) -> AnswerCheck:
        """Check a restored candidate without imposing raw wire marker syntax."""
        if not valid_answer_text(value):
            return AnswerCheck(None, _INVALID)
        if not self.policy.enabled:
            return AnswerCheck(value, _ACCEPT)
        request = self.request
        core = value.removeprefix(request.prefix).removesuffix(request.suffix)
        try:
            mask_review_answer(request.core, core, self.policy.rules)
        except ValueError:
            return AnswerCheck(None, ReplyValidationResult(False, VALIDATION_REASON_FABRICATED_TAG, None))
        policy = self.policy
        limit = None
        if policy.length is not None:
            ratio, extra = policy.length
            limit = len(request.core) * ratio + extra
        result = check_restored_text(request.core, core, None if self.input_problem else policy.nesting,
                                     limit, policy.scripts, policy.latin_policy, policy.glossary_text)
        # Shared checks also serve the released CLI, whose details may quote reply text.
        warning = VALIDATION_REASON_UNEXPECTED_LATIN if result.warning else None
        return AnswerCheck(value if result.accepted else None,
                           ReplyValidationResult(result.accepted, result.reason, warning))
