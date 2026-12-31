"""Prepare the exact native leaf request shared by preview and execution."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Iterator, Mapping

from llm_conductor.constants import (
    NATIVE_CONTENT_SEPARATOR,
    NATIVE_GLOSSARY_SEPARATOR,
    NATIVE_MASK_FORMAT_VERSION,
    NATIVE_PROMPT_CONTEXT,
    NATIVE_PROMPT_GLOSSARY,
    NATIVE_PROMPT_ORIGINAL,
    NATIVE_PROMPT_PATH,
    NATIVE_PROMPT_PREFIX,
    NATIVE_PROMPT_TEXT,
    NATIVE_STAGES,
    STAGE_REFINE,
)
from llm_conductor.core.api_client import create_api_client
from llm_conductor.core.cache import GlossaryPatternCache
from llm_conductor.core.native_identity import domain_digest, freeze_json, thaw_json
from llm_conductor.core.paths import valid_native_key_path, valid_native_relative_path
from llm_conductor.exceptions import TargetError
from llm_conductor.interfaces import ContentRulesProtocol, NativeRequestStageProtocol
from llm_conductor.l10n.context import KeyPath, LinguisticHint
from llm_conductor.l10n.native_context import NativeContext
from llm_conductor.l10n.native_prompt import CompiledPrompt
from llm_conductor.utils import mask_tags, split_boundary_whitespace


@dataclass(frozen=True)
class NativeGlossary:
    """Ordered matching terms and the canonical dependency digest."""

    entries: tuple[tuple[str, str, re.Pattern[str]], ...]
    digest: str

    @classmethod
    def compile(cls, terms: Mapping[str, str] | None) -> NativeGlossary:
        """Compile the selected glossary using the existing word-boundary semantics."""
        if terms is None:
            return cls((), domain_digest('glossary', None))
        cache = GlossaryPatternCache(max_size=max(1, len(terms)))
        entries = tuple((term, value, cache.get_or_compile(term)) for term, value in terms.items())
        return cls(entries, domain_digest('glossary', [[term, value] for term, value in terms.items()]))

    def select(self, text: str) -> tuple[tuple[str, str], ...]:
        """Return every matching term once, in glossary file order."""
        return tuple((term, value) for term, value, pattern in self.entries if pattern.search(text))


def content_digest(rules: ContentRulesProtocol) -> str:
    """Hash the native content and mask preparation policy."""
    return _content_digest(*rules.identity)


def _content_digest(include: str, protect: str) -> str:
    return domain_digest('content', {'include_pattern': include, 'protect_pattern': protect,
                                     'mask_format_version': NATIVE_MASK_FORMAT_VERSION})


@dataclass(frozen=True)
class NativeLeafRequest:
    """The prepared leaf, its restoration data, provenance and actual wire payload."""

    relative_path: str
    key_path: KeyPath
    stage: str
    protocol: str
    endpoint: str = field(repr=False)
    content_identity: tuple[str, str]
    input_text: str = field(repr=False)
    prefix: str = field(repr=False)
    core: str = field(repr=False)
    suffix: str = field(repr=False)
    masked_text: str = field(repr=False)
    tag_map: Mapping[str, str] = field(repr=False)
    hints: tuple[LinguisticHint, ...] = field(repr=False)
    glossary_entries: tuple[tuple[str, str], ...] = field(repr=False)
    _payload: Mapping[str, Any] = field(repr=False)

    def __post_init__(self) -> None:
        if not valid_native_relative_path(self.relative_path):
            raise TargetError(f'Invalid native request file identity: {self.relative_path!r}')
        if self.stage not in NATIVE_STAGES or not valid_native_key_path(self.key_path.segments):
            raise TargetError('Invalid native request stage or structural address.')
        object.__setattr__(self, 'tag_map', MappingProxyType(dict(self.tag_map)))
        object.__setattr__(self, '_payload', freeze_json(dict(self._payload)))

    @property
    def payload(self) -> dict[str, Any]:
        """Return a detached provider body, preserving the authoritative request."""
        return thaw_json(self._payload)

    @property
    def content_digest(self) -> str:
        """Provide the exact content identity material to request-key consumers."""
        return _content_digest(*self.content_identity)


def prepare_native_request(*, stage: NativeRequestStageProtocol, template: CompiledPrompt,
                           relative_path: str, path: KeyPath, value: str, original: Any,
                           context: NativeContext, glossary: NativeGlossary, rules: ContentRulesProtocol,
                           request_prefix: str | None = None) -> NativeLeafRequest | None:
    """Prepare a single eligible stage input with no network or persistent effects."""
    if (template.stage, template.authored_system, template.authored_user) != (stage.name, stage.system, stage.user):
        raise TargetError(f'Compiled prompt does not match the selected {stage.name} stage.')
    if template.uses_prefix and request_prefix is None:
        raise TargetError(f'prefix_missing: {relative_path} {stage.name} {path.report_key()}')
    if not rules.accepts(value):
        return None
    left, core, right = split_boundary_whitespace(value)
    masked, tag_map = mask_tags(core, rules)
    reference = ''
    reference_map: Mapping[str, str] = {}
    refine = stage.name == STAGE_REFINE
    if refine and isinstance(original, str) and original.strip():
        original_left, original_core, original_right = split_boundary_whitespace(original)
        reference_core, reference_map = mask_tags(original_core, rules)
        reference = original_left + reference_core + original_right

    hints = context.select(path)
    glossary_entries = glossary.select(original if refine and isinstance(original, str) else value)
    values = {
        NATIVE_PROMPT_TEXT: masked,
        NATIVE_PROMPT_CONTEXT: NATIVE_CONTENT_SEPARATOR.join(hint.instruction for hint in hints),
        NATIVE_PROMPT_GLOSSARY: NATIVE_CONTENT_SEPARATOR.join(
            NATIVE_GLOSSARY_SEPARATOR.join(entry) for entry in glossary_entries),
        NATIVE_PROMPT_ORIGINAL: reference,
        NATIVE_PROMPT_PATH: str(path),
        NATIVE_PROMPT_PREFIX: request_prefix if request_prefix is not None else '',
    }
    user = template.render(values, original_is_masked=bool(reference_map))
    payload = create_api_client(stage.api.protocol).build_request_payload(
        stage.api.model, user, template.system, stage.transport_sampling())
    return NativeLeafRequest(relative_path, path, stage.name, stage.api.protocol, stage.api.endpoint, rules.identity, value,
                             left, core, right, masked, tag_map, hints, glossary_entries, payload)


def string_leaves(document: Any, *, max_depth: int | None = None) -> Iterator[tuple[KeyPath, str]]:
    """Yield typed string-leaf addresses in input order within an optional depth limit."""
    pending = [(KeyPath(), document)]
    while pending:
        path, node = pending.pop()
        if max_depth is not None and path.depth() > max_depth:
            continue
        if isinstance(node, str):
            yield path, node
        elif isinstance(node, dict):
            pending.extend((path.append(key), value) for key, value in reversed(tuple(node.items())))
        elif isinstance(node, list):
            pending.extend((path.append(index), node[index]) for index in reversed(range(len(node))))
