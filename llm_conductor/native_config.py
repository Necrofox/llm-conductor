"""Immutable, versioned configuration shared by native job consumers."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from string import ascii_lowercase, ascii_uppercase
from types import MappingProxyType
from typing import Any, Mapping

from llm_conductor.constants import (
    MAX_OPENAI_STOP_SEQUENCES,
    NATIVE_SETUP_MARKERS,
    NATIVE_STAGES,
    VALID_LOG_LEVELS,
)
from llm_conductor.core.paths import validate_path_text
from llm_conductor.exceptions import ConfigValidationError
from llm_conductor.interfaces import PromptReadinessProtocol
from llm_conductor.l10n.content import ContentRules
from llm_conductor.l10n.native_context import resolve_instruction
from llm_conductor.l10n.native_prompt import check_prompt_readiness
from llm_conductor.l10n.tag_nesting import validate_void_tag_names
from llm_conductor.schema import (
    NATIVE_CONDUCTOR_SCHEMA,
    NATIVE_CONTEXT_SCHEMA,
    PROFILE_SCHEMA,
)

_ASCII_LOWER = str.maketrans(ascii_uppercase, ascii_lowercase)
_TRANSPORT_SAMPLING_NAMES = {
    'max_output_tokens': 'num_predict', 'context_window_tokens': 'num_ctx', 'stop_sequences': 'stop',
}


@dataclass(frozen=True)
class NativeEndpoint:
    """Resolved provider settings; credentials are kept out of representations."""

    endpoint: str
    protocol: str
    api_key_env: str
    api_key: str | None = field(repr=False)
    timeout_seconds: int
    max_attempts: int
    retry_backoff_base: float
    model: str
    keep_alive: str
    token_limit_parameter: str

    @classmethod
    def from_settings(cls, values: Mapping[str, Any], environ: Mapping[str, str]) -> NativeEndpoint:
        """Resolve the selected credential source without requiring access to the provider."""
        name = values['api_key_env']
        env_value = environ.get(name, '') if name else ''
        key = env_value if env_value.strip() else values['api_key']
        return cls(**{**values, 'api_key': key or None})

    def require_credentials(self, stage: str) -> None:
        """Check credentials for an operation that can call this endpoint."""
        if self.protocol == 'openai' and not (self.api_key and self.api_key.strip()):
            raise ConfigValidationError(
                f'{stage}.api.api_key: an API key is required; set api_key_env or api_key.'
            )

    def get_headers(self) -> dict[str, str]:
        """Return provider headers using the effective unexposed credential."""
        headers = {'Content-Type': 'application/json'}
        if self.protocol == 'openai' and self.api_key and self.api_key.strip():
            headers['Authorization'] = f'Bearer {self.api_key.strip()}'
        return headers


@dataclass(frozen=True)
class NativeStage:
    """One stage's endpoint, authored prompts and independent sampling tables."""

    name: str
    api: NativeEndpoint
    system: str = field(repr=False)
    user: str = field(repr=False)
    sampling_by_protocol: Mapping[str, Mapping[str, Any]]

    @property
    def sampling(self) -> Mapping[str, Any]:
        """The selected protocol's effective logical sampling values."""
        return self.sampling_by_protocol[self.api.protocol]

    @classmethod
    def from_settings(cls, name: str, values: Mapping[str, Any], environ: Mapping[str, str]) -> NativeStage:
        """Construct a stage from fully validated profile settings."""
        api = NativeEndpoint.from_settings(values['api'], environ)
        stage = cls(name, api, values['prompts']['system'], values['prompts']['user'], values['sampling'])
        if api.protocol == 'openai' and len(stage.sampling['stop_sequences']) > MAX_OPENAI_STOP_SEQUENCES:
            raise ConfigValidationError(
                f'{name}.sampling.openai.stop_sequences: at most {MAX_OPENAI_STOP_SEQUENCES} entries are allowed.'
            )
        return stage

    def setup_errors(self) -> tuple[str, ...]:
        """Report unresolved authored setup markers in both prompt fields."""
        return tuple(
            f'{self.name}.prompts.{name}: replace {marker} at offset {prompt.index(marker)} with task instructions.'
            for name, prompt in (('system', self.system), ('user', self.user))
            for marker in NATIVE_SETUP_MARKERS if marker in prompt
        )

    def transport_sampling(self) -> dict[str, Any]:
        """Translate native logical names to the existing provider client interface."""
        omitted = frozenset(self.sampling['omit_parameters'])
        values = {
            _TRANSPORT_SAMPLING_NAMES.get(name, name): list(value) if name == 'stop_sequences' else value
            for name, value in self.sampling.items() if name != 'omit_parameters' and name not in omitted
        }
        values['keep_alive'] = self.api.keep_alive or None
        values['max_tokens_param'] = self.api.token_limit_parameter
        return values


@dataclass(frozen=True)
class NativeProfile:
    """A complete selected profile, independent of other jobs and profiles."""

    name: str
    description: str
    preflight: Mapping[str, Any]
    content: ContentRules
    validation: Mapping[str, Any]
    stages: Mapping[str, NativeStage]

    @classmethod
    def from_toml(cls, document: Mapping[str, Any], *, source: str | None = None,
                  environ: Mapping[str, str] | None = None) -> NativeProfile:
        """Resolve and validate the complete profile, irrespective of stage selection."""
        values = PROFILE_SCHEMA.resolve_document(document, source)
        env = os.environ if environ is None else environ
        content = values['content']
        validation = values['validation']
        nesting = validation['tag_nesting']
        validate_void_tag_names(nesting['void_tags'], setting='[validation.tag_nesting].void_tags')
        tags = tuple(name.translate(_ASCII_LOWER) for name in nesting['void_tags'])
        validation = MappingProxyType({
            **validation, 'tag_nesting': MappingProxyType({**nesting, 'void_tags': tags})
        })
        stages = MappingProxyType({stage: NativeStage.from_settings(stage, values[stage], env)
                                   for stage in NATIVE_STAGES})
        return cls(values['meta']['name'], values['meta']['description'], values['preflight'],
                   ContentRules(content['include_pattern'], content['protect_pattern'], native=True),
                   validation, stages)

    def readiness_errors(self, selected: tuple[str, ...],
                         check_prompt: PromptReadinessProtocol | None = None) -> tuple[str, ...]:
        """Collect setup and grammar diagnostics for the required stages only."""
        errors: list[str] = []
        for name in selected:
            stage = self.stages[name]
            setup = stage.setup_errors()
            errors.extend(setup)
            if check_prompt is not None:
                errors.extend(check_prompt(name, stage.system, stage.user))
            elif not setup:
                errors.extend(check_prompt_readiness(name, stage.system, stage.user))
        return tuple(errors)


@dataclass(frozen=True)
class NativeConductor:
    """Shared effective settings with directories anchored at conductor.toml."""

    settings: Mapping[str, Any]

    @classmethod
    def from_toml(cls, document: Mapping[str, Any], path: str) -> NativeConductor:
        """Resolve the conductor and its relative directories without creating them."""
        resolved = NATIVE_CONDUCTOR_SCHEMA.resolve_document(document, path)
        base = os.path.dirname(os.path.abspath(path))
        directories = {}
        for name in ('logging', 'cache'):
            try:
                directory = validate_path_text(resolved[name]['dir'])
            except ValueError as exc:
                raise ConfigValidationError(f'Invalid {name}.dir: {exc}') from exc
            directories[name] = MappingProxyType({**resolved[name], 'dir': os.path.abspath(os.path.join(base, directory))})
        return cls(MappingProxyType({**resolved, **directories}))

    @property
    def cache_dir(self) -> str:
        """Effective default cache directory."""
        return str(self.settings['cache']['dir'])

    @property
    def log_dir(self) -> str:
        """Effective log directory."""
        return str(self.settings['logging']['dir'])

    @property
    def log_level(self) -> str:
        """Effective console log level."""
        return str(self.settings['logging']['level'])

    @property
    def cache_enabled(self) -> bool:
        """Effective disk cache participation."""
        return bool(self.settings['cache']['enabled'])

    @property
    def file_operation_timeout_seconds(self) -> int:
        """Timeout for command file operations."""
        return int(self.settings['limits']['file_operation_timeout_seconds'])

    @property
    def large_file_threshold_mib(self) -> int:
        """Threshold for large file diagnostics."""
        return int(self.settings['limits']['large_file_threshold_mib'])

    def with_session(self, *, log_level: str | None, cache_dir: str,
                     no_cache: bool) -> NativeConductor:
        """Apply resolved session selections without mutating shared settings."""
        logging = self.settings['logging']
        cache = self.settings['cache']
        level = logging['level'] if log_level is None else log_level.upper()
        if level not in VALID_LOG_LEVELS:
            raise ConfigValidationError(f'Invalid log level: expected one of {", ".join(VALID_LOG_LEVELS)}.')
        return NativeConductor(MappingProxyType({
            **self.settings,
            'logging': MappingProxyType({**logging, 'level': level}),
            'cache': MappingProxyType({**cache, 'dir': cache_dir, 'enabled': cache['enabled'] and not no_cache}),
        }))


def resolve_context(document: Mapping[str, Any], source: str) -> Mapping[str, Any]:
    """Resolve a native context catalog, including cross-row structural constraints."""
    resolved = NATIVE_CONTEXT_SCHEMA.resolve_document(document, source)
    names: set[str] = set()
    addresses: set[tuple[tuple[str | int, ...], str]] = set()
    for rule in resolved['rules']:
        name = rule['name']
        if name in names:
            raise ConfigValidationError(f'Invalid {source}: duplicate context rule name {name!r}.')
        names.add(name)
        try:
            re.compile(rule['pattern'])
        except (re.error, OverflowError, RecursionError) as exc:
            raise ConfigValidationError(f'Invalid {source}: rule {name!r} has an invalid regex.') from exc
    for override in resolved['overrides']:
        address = (override['key_path'], override['slot'])
        if address in addresses:
            raise ConfigValidationError(f'Invalid {source}: duplicate context override address and slot.')
        addresses.add(address)
    templates = resolved['templates']
    for instruction in (*resolved['rules'], *resolved['overrides']):
        text, template = instruction['text'], instruction['template']
        if text.strip() and template == '':
            continue
        if template.strip() and text == '' and template in templates:
            try:
                resolve_instruction(instruction, templates)
            except ConfigValidationError as error:
                raise ConfigValidationError(f'Invalid {source}: {error}') from error
            continue
        raise ConfigValidationError(f'Invalid {source}: each context instruction needs text or a known template.')
    return resolved
