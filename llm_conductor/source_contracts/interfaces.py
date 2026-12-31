"""Semantic interfaces owned by the released request and validation readers."""
from __future__ import annotations

import re
from typing import Any, Protocol, Sequence

from llm_conductor.interfaces import Logger
from llm_conductor.source_contracts.constants_115 import DEFAULT_CONTENT_IDENTITY


class ContentRulesProtocol(Protocol):
    """The two effective released content rules and their operations."""

    @property
    def mask_pattern(self) -> str: ...
    @property
    def identity(self) -> tuple[str, str]: ...
    def accepts(self, text: str) -> bool: ...
    def protected_spans(self, text: str) -> list[tuple[int, int]]: ...
    def protected_fragments(self, text: str) -> list[str]: ...


class RequestIdentityProtocol(Protocol):
    """Released key and diagnostic digest inputs."""

    def create_cache_key(self, operation_type: str, model: str, system_prompt: str,
                         enhanced_prompt: str, value: str, sampling_identity: str, *,
                         api_url: str = '', allowed_scripts: tuple[str, ...] = (),
                         content_identity: tuple[str, str] = DEFAULT_CONTENT_IDENTITY,
                         resource_key: str | None = None) -> str: ...

    def compute_fingerprints(self, operation_type: str, model: str, system_prompt: str,
                             prompt_template: str, hints_text: str, glossary_string: str,
                             sampling_identity: str, *, api_url: str = '',
                             allowed_scripts: tuple[str, ...] = (),
                             content_identity: tuple[str, str] = DEFAULT_CONTENT_IDENTITY,
                             resource_key: str | None = None) -> dict[str, str]: ...


class LinguisticAnalyzerProtocol(Protocol):
    """Hint lookup for a released structural path."""

    def analyze(self, key_path: Any, value: str) -> Sequence[Any]: ...


class GlossaryPatternCacheProtocol(Protocol):
    """Historical compiled glossary lookup."""

    def get_or_compile(self, term: str, use_word_boundaries: bool = True) -> re.Pattern: ...


class ScriptsConfigProtocol(Protocol):
    """Scripts are part of released request identity."""

    @property
    def allowed_scripts(self) -> tuple[str, ...]: ...


class ReplyValidationProtocol(ScriptsConfigProtocol, Protocol):
    """Settings read by released response checks."""

    @property
    def max_length_ratio(self) -> float: ...
    @property
    def max_length_slack(self) -> int: ...
    @property
    def latin_text_policy(self) -> str: ...


class TagNestingConfigProtocol(Protocol):
    """The released v1.1.5 optional nesting switch."""

    @property
    def enabled(self) -> bool: ...
    @property
    def check_tag_nesting(self) -> bool: ...
    @property
    def void_tags(self) -> tuple[str, ...]: ...


class RequestPreparationConfigProtocol(Protocol):
    """Only services used to render a released request."""

    @property
    def logger(self) -> Logger: ...
    @property
    def is_debug_mode(self) -> bool: ...
    @property
    def glossary_patterns_cache(self) -> GlossaryPatternCacheProtocol | None: ...
    @property
    def validation(self) -> ScriptsConfigProtocol: ...


class MaskingConfigProtocol(Protocol):
    """Services required to restore the released protected fragments."""

    @property
    def logger(self) -> Logger: ...
    @property
    def is_debug_mode(self) -> bool: ...
    @property
    def processing(self) -> ContentRulesProtocol: ...
    @property
    def max_error_display(self) -> int: ...


class ReplyValidationConfigProtocol(Protocol):
    """Configuration of historical reply validation."""

    @property
    def processing(self) -> ContentRulesProtocol: ...
    @property
    def validation(self) -> ReplyValidationProtocol: ...
