"""Pure conversion of released configuration for the explicit migration command."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping

from llm_conductor.constants import (
    MIGRATION_PROFILE_VERSION,
    MIGRATION_SOURCE_VERSION,
    MIGRATION_STYLE_BRANCH,
    NATIVE_SCHEMA_VERSION,
    STAGE_REFINE,
    STAGE_TRANSFORM,
)
from llm_conductor.core.api_client import create_api_client
from llm_conductor.exceptions import ConfigValidationError
from llm_conductor.l10n.native_prompt import compile_prompt
from llm_conductor.migration_context import context_for_prompts
from llm_conductor.migration_legacy import (
    convert_legacy_conductor,
    convert_legacy_profile,
)
from llm_conductor.migration_prompt import (
    PromptMigrationError,
    PromptStatus,
    compile_released_prompt,
    prompt_branches,
)
from llm_conductor.native_config import NativeConductor, NativeProfile, NativeStage
from llm_conductor.source_contracts import schema_114, schema_115
from llm_conductor.source_contracts.configuration_115 import (
    ConfigData,
    RuntimeConfigFactory,
)
from llm_conductor.source_contracts.constants_115 import (
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    VALID_API_TYPES,
)
from llm_conductor.source_contracts.provider import build_model_payload
from llm_conductor.toml_render import serialize_document

_Document = Mapping[str, Any]
_Sections = Mapping[str, _Document]
_STAGES = ((OPERATION_TRANSLATION, STAGE_TRANSFORM), (OPERATION_VERIFICATION, STAGE_REFINE))
_SAMPLING = {'num_predict': 'max_output_tokens', 'num_ctx': 'context_window_tokens', 'stop': 'stop_sequences'}


def released_version(conductor: _Document, profile: _Document, requested: str | None, *,
                     additional: tuple[_Document, ...] = (), legacy_manifest: bool = False) -> str:
    """Resolve the source release using both documents in their selected roles.

    Args:
        conductor: Unversioned conductor document.
        profile: Unversioned model document.
        requested: Optional explicit choice among compatible releases.
        additional: Other effective profiles selected by the same manifest.
        legacy_manifest: The manifest uses a released strict selector, even if false.

    Returns:
        The selected released schema version.

    Raises:
        ConfigValidationError: No consistent or unambiguous choice exists.
    """
    matches = []
    for version, schema in ((MIGRATION_SOURCE_VERSION, schema_114), (MIGRATION_PROFILE_VERSION, schema_115)):
        if legacy_manifest and version != MIGRATION_SOURCE_VERSION:
            continue
        try:
            schema.CONDUCTOR_SCHEMA.resolve(conductor)
            for model in (profile, *additional):
                schema.LLM_SCHEMA.resolve(model)
        except (ConfigValidationError, OverflowError):
            continue
        matches.append(version)
    if not matches or (requested is not None and requested not in matches):
        raise ConfigValidationError('Incompatible released configuration or --source-version.')
    if requested is not None:
        return requested
    if len(matches) != 1:
        raise ConfigValidationError('Ambiguous configuration. Specify --source-version ' + ' or '.join(matches) + '.')
    return matches[0]


def _rename(values: _Document, **names: str) -> dict[str, Any]:
    return {names.get(key, key): list(value) if isinstance(value, tuple) else value
            for key, value in values.items()}


def _conductor(settings: _Sections) -> dict[str, Any]:
    logging = _rename(settings['logging'], extended_diagnostic='trace_enabled')
    logging['save_rejected_responses'] = settings['validation']['save_rejected_replies']
    return {
        'schema_version': NATIVE_SCHEMA_VERSION,
        'logging': logging,
        'cache': _rename(settings['cache'], max_size='max_entries', auto_save_interval='save_every_entries',
                         glossary_patterns_max_size='max_glossary_patterns'),
        'dedup': dict(settings['dedup']),
        'resume': _rename(settings['resume'], save_interval='save_every_changes'),
        'heartbeat': _rename(settings['heartbeat'], interval_sec='interval_seconds'),
        'limits': _rename(settings['limits'], large_file_threshold_mb='large_file_threshold_mib',
                          file_operation_timeout='file_operation_timeout_seconds',
                          max_error_display='max_diagnostic_items', dedup_log_interval='dedup_log_every_hits'),
        'resilience': _rename(settings['resilience'], fail_on_any_error='fail_on_degraded_leaf'),
    }


def _stage(source: _Sections, operation: str) -> dict[str, Any]:
    api = _rename(source[f'{operation}.api'], url='endpoint', type='protocol', key_env='api_key_env',
                  key='api_key', timeout='timeout_seconds', max_retries='max_attempts',
                  retry_backoff_factor='retry_backoff_base', max_tokens_param='token_limit_parameter')
    api['max_attempts'] = max(1, api['max_attempts'])
    sampling = {}
    for protocol in VALID_API_TYPES:
        values = _rename(source[f'{operation}.sampling.{protocol}'], **_SAMPLING)
        values['omit_parameters'] = [_SAMPLING.get(name, name) for name in values['omit_parameters']]
        sampling[protocol] = values
    return {'api': api, 'sampling': sampling, 'prompts': dict(source[f'{operation}.prompts'])}


def _profile(source: _Sections, policy: _Document) -> dict[str, Any]:
    return {
        'schema_version': NATIVE_SCHEMA_VERSION,
        'meta': dict(source['meta']),
        'content': _rename(source['processing'], required_content_pattern='include_pattern',
                           mask_pattern='protect_pattern'),
        'preflight': _rename(source['preflight'], check_availability='enabled', timeout='timeout_seconds'),
        'validation': {
            'enabled': policy['enabled'],
            'length': {'enabled': True, 'max_ratio': policy['max_length_ratio'],
                       'extra_chars': policy['max_length_slack']},
            'scripts': {'enabled': True, 'allowed': list(source['validation']['allowed_scripts']),
                        'latin_policy': policy['latin_text_policy']},
            'tag_nesting': {'enabled': policy['check_tag_nesting'], 'void_tags': list(policy['void_tags'])},
        },
        **{stage: _stage(source, operation) for operation, stage in _STAGES},
    }


def _verify_stage(runtime: dict[str, Any], stage: NativeStage, context_key: bool, *, pending: bool = False) -> None:
    """Compare wire payloads with distinct placeholders for each optional slot."""
    template = compile_prompt(stage.name, stage.system, stage.user)
    if (runtime['api_url'], runtime['api_type'], runtime['api_key'], runtime['api_timeout'],
            max(1, runtime['max_retries']), runtime['retry_backoff_factor']) != (
            stage.api.endpoint, stage.api.protocol, stage.api.api_key, stage.api.timeout_seconds,
            stage.api.max_attempts, stage.api.retry_backoff_base):
        raise ConfigValidationError('Endpoint settings changed.')
    client = create_api_client(stage.api.protocol)
    for released, rendered in prompt_branches(template, runtime['prompt'], context_key=context_key):
        # A provisional user field still needs the same endpoint, system and
        # sampling proof. Its exact user bytes are checked with real job data.
        expected = build_model_payload('', dict(runtime, prompt=rendered if pending else released))
        actual = client.build_request_payload(stage.api.model, rendered, template.system, stage.transport_sampling())
        if expected != actual:
            raise ConfigValidationError('Provider request changed.')


@dataclass(frozen=True, repr=False)
class ConfigurationProjection:
    """In-memory settings with the released prompts still awaiting compilation."""

    source: ConfigData
    conductor: dict[str, Any]
    profile: dict[str, Any]


def project_configuration(conductor: _Document, profile: _Document, path: str,
                          environ: Mapping[str, str]) -> ConfigurationProjection:
    """Materialize released defaults independently of prompt readiness.

    Args:
        conductor: Released conductor document.
        profile: Released profile, including literal credentials and variable names.
        path: Absolute conductor path for resolving directories.
        environ: Captured environment used only to resolve effective credentials.

    Returns:
        The released runtime settings and both draft documents. The drafts
        still contain released prompt syntax and must not be installed.

    Raises:
        ConfigValidationError: A source setting is invalid.
    """
    try:
        source = ConfigData.from_toml(profile, conductor, base_dir=os.path.dirname(path),
                                      environ=environ, require_api_key=False)
        # Read literal credentials from schema values, never from the resolved endpoint.
        settings = schema_115.CONDUCTOR_SCHEMA.resolve(conductor)
        model = schema_115.LLM_SCHEMA.resolve(profile)
        config = _conductor(settings)
        config['logging']['level'] = source.log_level
        draft = _profile(model, settings['validation'])
        draft[STAGE_TRANSFORM]['api']['protocol'] = source.translation.api.api_type
        draft[STAGE_REFINE]['api']['protocol'] = source.verification.api.api_type
        return ConfigurationProjection(source, config, draft)
    except (ConfigValidationError, ValueError, OverflowError, RecursionError):
        raise ConfigValidationError('Invalid released configuration settings.') from None


@dataclass(frozen=True, repr=False)
class ConvertedConfiguration:
    """Checked installation bytes and safe setup diagnostics for one selection."""

    conductor: bytes
    profile: bytes
    context: bytes | None
    notices: tuple[str, ...]
    pending_prompts: tuple[tuple[str, str], ...] = ()


def convert_branches(version: str, conductor: _Document, profile: _Document, path: str,
                     environ: Mapping[str, str], context: bytes | None, *,
                     for_job: bool = False) -> dict[str, ConvertedConfiguration]:
    """Compile every source branch through the same single-profile verification.

    Args:
        version: Release proved for all selected documents.
        conductor: Original conductor settings.
        profile: Original model settings.
        path: Absolute conductor location.
        environ: Captured environment for offline resolution.
        context: Selected converted context, if any.
        for_job: Allow provisional candidates requiring explicit work proof.

    Returns:
        Verified outputs keyed by branch. A single-profile release uses the style slot.
    """
    if version == MIGRATION_PROFILE_VERSION:
        return {MIGRATION_STYLE_BRANCH: convert_profile_release(
            conductor, profile, path, environ, context=context, for_job=for_job)}
    if version != MIGRATION_SOURCE_VERSION:
        raise ConfigValidationError('Unsupported source release.')
    try:
        upgraded = convert_legacy_conductor(conductor)
        profiles = convert_legacy_profile(profile)
    except (ConfigValidationError, ValueError, OverflowError, RecursionError):
        raise ConfigValidationError('Invalid legacy configuration settings.') from None
    return {name: convert_profile_release(upgraded, model, path, environ, context=context, for_job=for_job)
            for name, model in profiles.items()}


def convert_profile_release(conductor: _Document, profile: _Document, path: str,
                            environ: Mapping[str, str], *, context: bytes | None = None,
                            for_job: bool = False) -> ConvertedConfiguration:
    """Prepare and check both v10 documents from a released single-profile configuration.

    Args:
        conductor: Parsed released conductor settings.
        profile: Parsed released model settings.
        path: Absolute conductor destination for relative directories.
        environ: Environment captured once for both readers.
        context: Projected released catalog, if selected for conversion.
        for_job: Keep data-dependent candidates for work verification only.

    Returns:
        Validated documents with any unready stages identified.

    Raises:
        ConfigValidationError: The selected settings or requests cannot be preserved.
    """
    try:
        projection = project_configuration(conductor, profile, path, environ)
        source = projection.source
        context_key = False
        pending: dict[str, str] = {}
        if context is not None:
            users = tuple(projection.profile[name]['prompts']['user'] for _, name in _STAGES)
            try:
                context, context_key = context_for_prompts(context, users)
            except PromptMigrationError as exc:
                if not for_job:
                    raise
                pending.update((name, str(exc)) for _, name in _STAGES)
        compiled = projection.profile.copy()
        for _, stage in _STAGES:
            settings = projection.profile[stage]
            prompts = settings['prompts']
            candidate = compile_released_prompt(stage, prompts['system'], prompts['user'], context_key=context_key)
            if for_job and candidate.status == PromptStatus.NEEDS_JOB:
                pending[stage] = candidate.reason
            else:
                candidate.require_configuration()
            compiled[stage] = dict(settings, prompts={'system': candidate.system, 'user': candidate.user})
        config_bytes, config_doc = serialize_document(projection.conductor)
        profile_bytes, profile_doc = serialize_document(compiled)
        current = NativeConductor.from_toml(config_doc, path)
        if (current.cache_dir, current.log_dir) != (os.path.abspath(source.cache_dir), os.path.abspath(source.log_dir)):
            raise ConfigValidationError('Directory resolution changed.')
        target = NativeProfile.from_toml(profile_doc, environ=environ)
        runtime = RuntimeConfigFactory(source)
        notices: list[str] = []
        for operation, stage in _STAGES:
            selected = target.stages[stage]
            if errors := selected.setup_errors():
                if stage in pending:
                    raise PromptMigrationError(f'{stage}: Complete the unresolved setup before work verification.')
                notices.extend(errors)
            else:
                _verify_stage(runtime.get_stage_config(operation), selected, context_key, pending=stage in pending)
    except PromptMigrationError:
        raise
    except (ConfigValidationError, ValueError, OverflowError):
        raise ConfigValidationError('Cannot prove an exact ordinary configuration conversion.') from None
    return ConvertedConfiguration(config_bytes, profile_bytes, context, tuple(notices), tuple(pending.items()))
