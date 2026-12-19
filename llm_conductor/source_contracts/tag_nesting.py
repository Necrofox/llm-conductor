# Frozen from released source; see doc/contracts/source-releases.md.
"""Nesting checks for the supported XML-like tags in one string leaf."""
from __future__ import annotations

from dataclasses import dataclass
from string import ascii_lowercase, ascii_uppercase
from typing import TYPE_CHECKING

import regex

from llm_conductor.exceptions import ConfigValidationError
from llm_conductor.source_contracts.constants_115 import (
    VALIDATION_REASON_INVALID_TAG_NESTING,
    VALIDATION_WARNING_TAG_NESTING_SKIPPED,
)

if TYPE_CHECKING:
    from llm_conductor.interfaces import Logger
    from llm_conductor.source_contracts.interfaces import TagNestingConfigProtocol

_NAME = r'[\p{L}_:][\w:.-]*+'
_NAME_PATTERN = regex.compile(_NAME, regex.VERSION0)
_SPACE = r'[ \t\r\n]'
_QUOTED = r'''(?:"[^"]*+"|'[^']*+')'''
_OPAQUE_END = {'<!--': '-->', '<![CDATA[': ']]>', '<?': '?>'}
_TOKEN = regex.compile(
    rf'(?P<opaque><!--|<!\[CDATA\[|<\?)'
    rf'|</(?P<close>{_NAME}){_SPACE}*+>'
    rf'|<(?P<open>{_NAME})(?:(?P<argument>{_SPACE}*+={_SPACE}*+{_QUOTED})'
    rf'|(?:{_SPACE}++{_NAME}{_SPACE}*+={_SPACE}*+{_QUOTED})*+)'
    rf'{_SPACE}*+(?P<self_close>/)?>',
    regex.VERSION0,
)
_ASCII_LOWER = str.maketrans(ascii_uppercase, ascii_lowercase)


def validate_void_tag_names(names: tuple[str, ...]) -> None:
    """Validate the configured names against the same grammar as the scanner.

    Args:
        names: The configured standalone tag names.

    Raises:
        ConfigValidationError: A name does not match the supported grammar.
    """
    for name in names:
        if _NAME_PATTERN.fullmatch(name) is None:
            raise ConfigValidationError(
                f"Invalid [validation].void_tags name {name!r}; use a bare tag name"
            )


@dataclass(frozen=True)
class TagNestingRules:
    """Immutable nesting policy shared by all answer paths in one command."""

    void_tags: frozenset[str]

    @classmethod
    def from_config(cls, config: TagNestingConfigProtocol) -> TagNestingRules | None:
        """Return the active policy, if both validation switches are enabled."""
        if not (config.enabled and config.check_tag_nesting):
            return None
        return cls(frozenset(name.translate(_ASCII_LOWER) for name in config.void_tags))

    def problem(self, text: str) -> str | None:
        """Return the first unmatched tag and its one-based character position.

        Positions refer to the peeled leaf. Only complete supported tokens
        participate in the stack. Complete opaque sections are skipped as units.

        Args:
            text: Unmasked source or answer text.

        Returns:
            An actionable description of crossed or unbalanced tags, or None.
        """
        text = text.strip()
        stack: list[tuple[str, int]] = []
        cursor = 0
        last_opaque_end: dict[str, int] = {}
        while (match := _TOKEN.search(text, cursor)) is not None:
            cursor = match.end()
            opaque = match['opaque']
            if opaque is not None:
                terminator = _OPAQUE_END[opaque]
                if opaque not in last_opaque_end:
                    last_opaque_end[opaque] = text.rfind(terminator)
                if cursor <= last_opaque_end[opaque]:
                    cursor = text.index(terminator, cursor) + len(terminator)
                continue
            position = match.start() + 1
            closing = match['close']
            if closing is not None:
                if not stack:
                    return f"unexpected </{closing}> at character {position}"
                expected, opened_at = stack.pop()
                if closing != expected:
                    return (
                        f"found </{closing}> at character {position}, expected </{expected}> "
                        f"for <{expected}> opened at character {opened_at}"
                    )
                continue
            name = match['open']
            if match['self_close'] is None and (
                match['argument'] is not None or name.translate(_ASCII_LOWER) not in self.void_tags
            ):
                stack.append((name, position))
        if stack:
            name, position = stack[-1]
            return f"missing </{name}> for <{name}> opened at character {position}"
        return None

    def for_input(self, text: str, logger: Logger, location: str) -> TagNestingRules | None:
        """Check the stage input and diagnose an inherited defect once."""
        problem = self.problem(text)
        if problem is None:
            return self
        logger.warning(
            f"{location}: {VALIDATION_WARNING_TAG_NESTING_SKIPPED}: stage input has {problem}. "
            "Fix the input tags to enable nesting validation for this leaf."
        )
        return None

    def allows_saved(self, value: str, origin: str, *, logger: Logger, location: str) -> bool:
        """Check a restored candidate against an already checked stage input."""
        problem = self.problem(value)
        if problem is None:
            return True
        logger.warning(
            f"{location}: ignoring {origin} answer: "
            f"{VALIDATION_REASON_INVALID_TAG_NESTING}: {problem}."
        )
        return False
