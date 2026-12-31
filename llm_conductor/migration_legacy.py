"""Explicit projection of released configuration into single-profile documents."""
from __future__ import annotations

import copy
import os
from typing import Any, Mapping

from llm_conductor.exceptions import ConfigValidationError
from llm_conductor.migration_schema import legacy_schema
from llm_conductor.source_contracts.constants_115 import (
    MIGRATION_BRANCHES,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    TAG_NESTING_SETTING_NAMES,
)
from llm_conductor.source_contracts.interfaces import ContentRulesProtocol
from llm_conductor.source_contracts.schema_115 import CONDUCTOR_SCHEMA
from llm_conductor.source_contracts.tag_nesting import validate_void_tag_names


def expand_legacy(document: Mapping[str, Any], name: str) -> dict[str, Any]:
    """Resolve every fixed setting against the released source defaults.

    Args:
        document: Parsed source TOML.
        name: Source schema filename.

    Returns:
        A complete nested source document.
    """
    resolved = legacy_schema(name).resolve(document)
    result: dict[str, Any] = {}
    for path, values in resolved.items():
        node = result
        for part in path.split('.'):
            node = node.setdefault(part, {})
        node.update({key: list(value) if isinstance(value, tuple) else copy.deepcopy(value)
                     for key, value in values.items()})
    return result


def convert_legacy_profile(document: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Preserve both legacy translation branches as explicit current profiles."""
    source = expand_legacy(document, 'llm.toml')
    profiles = {}
    for branch in MIGRATION_BRANCHES:
        target = copy.deepcopy(source)
        for operation in (OPERATION_TRANSLATION, OPERATION_VERIFICATION):
            stage = source[operation]
            user = stage['prompts'][branch if operation == OPERATION_TRANSLATION else 'edit']
            sampling = copy.deepcopy(stage['sampling'])
            if operation == OPERATION_TRANSLATION:
                selected = sampling.pop(branch)
                for other in MIGRATION_BRANCHES:
                    sampling.pop(other, None)
                sampling.update(selected)
            target[operation]['prompts'] = {'system': stage['prompts']['system'], 'user': user}
            target[operation]['sampling'] = {
                'ollama': copy.deepcopy(sampling), 'openai': copy.deepcopy(sampling),
            }
        profiles[branch] = target
    return profiles


def convert_legacy_conductor(document: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve released defaults before removing the leaf publication trigger.

    Args:
        document: Parsed source conductor.toml.

    Returns:
        Current settings with the effective released timer made explicit.

    Raises:
        ConfigValidationError: Source settings have invalid types or intervals.
    """
    source = dict(document)
    new_validation = {}
    validation = source.get('validation')
    if isinstance(validation, Mapping):
        source['validation'] = legacy_validation = dict(validation)
        for key in TAG_NESTING_SETTING_NAMES:
            if key in legacy_validation:
                new_validation[key] = legacy_validation.pop(key)
    target = expand_legacy(source, 'conductor.toml')
    if new_validation:
        resolved = CONDUCTOR_SCHEMA.resolve({'validation': new_validation})['validation']
        validate_void_tag_names(resolved['void_tags'])
        target['validation'].update(new_validation)
    heartbeat = target['heartbeat']
    for key in ('interval', 'interval_sec'):
        if heartbeat[key] < 0:
            raise ConfigValidationError(f'heartbeat.{key} must be non-negative, got {heartbeat[key]}')
    del heartbeat['interval']
    return target


def legacy_runtime(document: Mapping[str, Any], operation: str, branch: str,
                   processing: ContentRulesProtocol, environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Assemble effective flat request settings using pinned 1.1.4 defaults.

    Args:
        document: Parsed legacy llm.toml; absent settings use released defaults.
        operation: ``translation`` or ``verification``.
        branch: ``style`` or ``strict``; verification always uses its edit prompt.
        processing: Content rules resolved from the converted source profile.
        environ: Environment for key_env lookup; None uses os.environ. A blank
            environment key falls back to the literal API key, then None.

    Returns:
        A detached runtime mapping with effective prompts, sampling, transport,
        credentials and content policy. No current defaults are applied.

    Raises:
        ConfigValidationError: The source document violates the legacy schema.
    """
    source = expand_legacy(document, 'llm.toml')
    stage = source[operation]
    api = stage['api']
    sampling = copy.deepcopy(stage['sampling'])
    if operation == OPERATION_TRANSLATION:
        selected = sampling.pop(branch)
        for other in MIGRATION_BRANCHES:
            sampling.pop(other, None)
        sampling.update(selected)
    sampling['temp'] = sampling.pop('temperature')
    env = os.environ if environ is None else environ
    env_key = env.get(api['key_env'], '') if api['key_env'] else ''
    key = (env_key if env_key.strip() else api['key']) or None
    return dict(sampling, api_type=api['type'].lower(), api_url=api['url'], model=api['model'],
                api_key=key, api_timeout=api['timeout'], max_retries=api['max_retries'],
                retry_backoff_factor=api['retry_backoff_factor'], keep_alive=api['keep_alive'],
                max_tokens_param=api['max_tokens_param'], system_prompt=stage['prompts']['system'],
                prompt=stage['prompts'][branch if operation == OPERATION_TRANSLATION else 'edit'],
                processing=processing, allowed_scripts=tuple(source['validation']['allowed_scripts']))


def _validate_profile_tables(document: Mapping[str, Any]) -> None:
    """Reject malformed containers before inspecting format markers."""
    for operation in (OPERATION_TRANSLATION, OPERATION_VERIFICATION):
        stage = document.get(operation, {})
        if not isinstance(stage, Mapping):
            raise ConfigValidationError(f'Invalid profile: [{operation}] must be a table')
        for name in ('api', 'prompts', 'sampling'):
            table = stage.get(name, {})
            if not isinstance(table, Mapping):
                raise ConfigValidationError(f'Invalid profile: [{operation}.{name}] must be a table')


def is_legacy_profile(document: Mapping[str, Any]) -> bool:
    """Recognize source-only selectors instead of guessing an overlapping shape."""
    _validate_profile_tables(document)
    return (any(name in document.get(OPERATION_TRANSLATION, {}).get(table, {})
                for table in ('prompts', 'sampling') for name in MIGRATION_BRANCHES)
            or 'edit' in document.get(OPERATION_VERIFICATION, {}).get('prompts', {}))


def is_current_profile(document: Mapping[str, Any]) -> bool:
    """Recognize an explicit current profile; empty documents remain source inputs."""
    _validate_profile_tables(document)
    current = any('user' in document.get(stage, {}).get('prompts', {})
                  for stage in (OPERATION_TRANSLATION, OPERATION_VERIFICATION))
    current = current or any(transport in document.get(stage, {}).get('sampling', {})
                             for stage in (OPERATION_TRANSLATION, OPERATION_VERIFICATION) for transport in ('ollama', 'openai'))
    old = is_legacy_profile(document)
    if current and old:
        raise ConfigValidationError('Mixed legacy and current profile settings are unsupported')
    return current
