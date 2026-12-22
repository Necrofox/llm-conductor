"""Released v1.1.5 effective configuration and runtime settings semantics, isolated for explicit migration."""

import os
from dataclasses import dataclass, replace
from typing import Any, Dict, Mapping, Optional, Tuple

from llm_conductor.exceptions import ConfigValidationError
from llm_conductor.source_contracts.constants_115 import (
    DEBUG_LOG_LEVELS,
    DEFAULT_MAX_TOKENS_PARAM,
    DEFAULT_VALIDATION_CHECK_TAG_NESTING,
    DEFAULT_VALIDATION_VOID_TAGS,
    LANGUAGE_SETUP_MARKERS,
    LLM_CONFIG_FILENAME,
    MAX_OPENAI_STOP_SEQUENCES,
    MAX_TEMPERATURE,
    MAX_TOP_P,
    MIN_TEMPERATURE,
    MIN_TOP_P,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    PROFILE_MIGRATION_HINT,
    RESOURCE_KEY_MARKER,
    SAMPLING_OMITTABLE_NAMES,
    SAMPLING_OMITTABLE_PARAMETERS,
    VALID_ALLOWED_SCRIPTS,
    VALID_API_TYPES,
    VALID_LATIN_POLICIES,
    VALID_LOG_LEVELS,
    VALID_MAX_TOKENS_PARAMS,
)
from llm_conductor.source_contracts.content import ContentRules
from llm_conductor.source_contracts.schema_115 import CONDUCTOR_SCHEMA, LLM_SCHEMA
from llm_conductor.source_contracts.tag_nesting import validate_void_tag_names

SectionValues = Mapping[str, Any]

@dataclass(frozen=True)
class APIConfig:
    """One API endpoint: transport, model, system prompt and key."""

    url: str
    api_type: str
    timeout: int
    max_retries: int
    retry_backoff_factor: float
    model: str
    system_prompt: str = ""
    api_key: Optional[str] = None
    key_env: str = ""
    keep_alive: str = ""
    max_tokens_param: str = DEFAULT_MAX_TOKENS_PARAM

    @classmethod
    def from_section(cls, api: SectionValues, system_prompt: str,
                     environ: Mapping[str, str]) -> 'APIConfig':
        """
        Build an endpoint from a resolved [<stage>.api] table.

        The key comes from the environment variable named by key_env when it
        is set and non-empty, otherwise from the literal key.

        Args:
            api: Resolved values of the [<stage>.api] table.
            system_prompt: System prompt of the stage.
            environ: Environment to look key_env up in.

        Returns:
            The endpoint configuration (not yet validated).
        """
        key_env = api["key_env"]
        env_key = environ.get(key_env, "") if key_env else ""
        api_key = env_key if env_key.strip() else api["key"]
        return cls(
            url=api["url"],
            api_type=api["type"].lower(),
            timeout=api["timeout"],
            max_retries=api["max_retries"],
            retry_backoff_factor=api["retry_backoff_factor"],
            model=api["model"],
            system_prompt=system_prompt,
            api_key=api_key or None,
            key_env=key_env,
            keep_alive=api["keep_alive"],
            max_tokens_param=api["max_tokens_param"],
        )

    def get_headers(self) -> Dict[str, str]:
        """
        Build the HTTP headers of a request to this endpoint.

        Returns:
            Content type plus a Bearer token for 'openai' endpoints with a key.
        """
        headers = {
            "Content-Type": "application/json"
        }

        if self.api_key and self.api_key.strip() and self.api_type == 'openai':
            headers["Authorization"] = f"Bearer {self.api_key.strip()}"

        return headers

    def validate(self, *, require_api_key: bool = True) -> None:
        """
        Check the endpoint invariants.

        Args:
            require_api_key: Require OpenAI credentials; false for offline commands.

        Raises:
            ConfigValidationError: On an empty URL or model, an unknown
                api_type, a non-positive timeout, a missing key for 'openai',
                or an unrecognized max_tokens_param.
        """
        if not self.url:
            raise ConfigValidationError("API URL cannot be empty")

        if self.api_type not in VALID_API_TYPES:
            raise ConfigValidationError(
                f"Invalid api_type: '{self.api_type}'. "
                f"Must be one of {VALID_API_TYPES}"
            )

        if self.timeout <= 0:
            raise ConfigValidationError(
                f"timeout must be positive, got {self.timeout}"
            )

        if not self.model:
            raise ConfigValidationError("model cannot be empty")

        if require_api_key and self.api_type == 'openai' and not self.api_key:
            source = (f"environment variable '{self.key_env}' is unset or empty and key is empty"
                      if self.key_env else "set key_env or key")
            raise ConfigValidationError(
                f"api_key is required for api_type='openai' "
                f"(OpenAI, DeepSeek, OpenRouter): {source}"
            )

        if self.max_tokens_param not in VALID_MAX_TOKENS_PARAMS:
            raise ConfigValidationError(
                f"max_tokens_param must be one of {VALID_MAX_TOKENS_PARAMS}, "
                f"got '{self.max_tokens_param}'"
            )


@dataclass(frozen=True)
class SamplingConfig:
    """Sampling parameters of one transport, shared structurally by both stages."""

    temp: float
    num_predict: int
    num_ctx: int
    top_p: float
    top_k: int
    repeat_penalty: float
    frequency_penalty: float
    presence_penalty: float
    stop: Tuple[str, ...] = ()
    omit_parameters: Tuple[str, ...] = ()

    @classmethod
    def from_section(cls, values: SectionValues) -> 'SamplingConfig':
        """Build sampling from one resolved transport table.

        Args:
            values: Schema-resolved sampling values.

        Returns:
            An immutable sampling configuration.
        """
        return cls(
            temp=values["temperature"], num_predict=values["num_predict"], num_ctx=values["num_ctx"],
            top_p=values["top_p"], top_k=values["top_k"], repeat_penalty=values["repeat_penalty"],
            frequency_penalty=values["frequency_penalty"], presence_penalty=values["presence_penalty"],
            stop=tuple(values["stop"]), omit_parameters=tuple(values["omit_parameters"]),
        )

    def validate(self) -> None:
        """
        Check the sampling invariants.

        Raises:
            ConfigValidationError: On temperature or top_p out of range, or a
                non-positive num_predict / num_ctx.
        """
        if not MIN_TEMPERATURE <= self.temp <= MAX_TEMPERATURE:
            raise ConfigValidationError(
                f"temp must be between {MIN_TEMPERATURE} and {MAX_TEMPERATURE}, got {self.temp}"
            )

        if not MIN_TOP_P <= self.top_p <= MAX_TOP_P:
            raise ConfigValidationError(
                f"top_p must be between {MIN_TOP_P} and {MAX_TOP_P}, got {self.top_p}"
            )

        if self.num_predict <= 0:
            raise ConfigValidationError(
                f"num_predict must be positive, got {self.num_predict}"
            )

        if self.num_ctx <= 0:
            raise ConfigValidationError(
                f"num_ctx must be positive, got {self.num_ctx}"
            )

        unknown = [name for name in self.omit_parameters if name not in SAMPLING_OMITTABLE_NAMES]
        if unknown:
            allowed = ", ".join(SAMPLING_OMITTABLE_PARAMETERS)
            raise ConfigValidationError(
                f"omit_parameters has unknown sampling names: {', '.join(unknown)}. "
                f"Allowed: {allowed}"
            )


@dataclass(frozen=True)
class StageConfig:
    """One stage's endpoint, user prompt and independent transport sampling."""

    api: APIConfig
    user_prompt: str
    openai: SamplingConfig
    ollama: SamplingConfig

    @classmethod
    def from_sections(cls, stage: str, values: Mapping[str, Mapping[str, Any]],
                      environ: Mapping[str, str]) -> 'StageConfig':
        """Build a stage from schema-resolved sections.

        Args:
            stage: Translation or verification section prefix.
            values: Resolved model-profile sections.
            environ: Environment used to resolve endpoint credentials.

        Returns:
            An immutable stage with independent transport sampling.
        """
        return cls(
            api=APIConfig.from_section(values[f"{stage}.api"], values[f"{stage}.prompts"]["system"], environ),
            user_prompt=values[f"{stage}.prompts"]["user"],
            openai=SamplingConfig.from_section(values[f"{stage}.sampling.openai"]),
            ollama=SamplingConfig.from_section(values[f"{stage}.sampling.ollama"]),
        )

    @property
    def sampling(self) -> SamplingConfig:
        """Sampling selected by the endpoint's explicit transport type."""
        return self.openai if self.api.api_type == 'openai' else self.ollama

    def require_ready(self, operation: str) -> None:
        """Reject unresolved template language markers before any HTTP request.

        Args:
            operation: Stage name used to identify incomplete prompt fields.

        Raises:
            ConfigValidationError: A prompt contains a language setup marker.
        """
        missing = [
            f"{operation}.prompts.{key}: {marker}"
            for key, prompt in (("system", self.api.system_prompt), ("user", self.user_prompt))
            for marker in LANGUAGE_SETUP_MARKERS if marker in prompt
        ]
        if missing:
            raise ConfigValidationError(
                "Configure language names in prompts before use: " + "; ".join(missing)
            )


@dataclass(frozen=True)
class PreflightConfig:
    """Endpoint check performed before the run ([preflight] of llm.toml)."""

    check_availability: bool
    timeout: int

    def validate(self) -> None:
        """
        Raises:
            ConfigValidationError: On a non-positive timeout.
        """
        if self.timeout <= 0:
            raise ConfigValidationError(f"preflight timeout must be positive, got {self.timeout}")


@dataclass(frozen=True)
class LimitsConfig:
    """Safety limits ([limits] of conductor.toml)."""

    max_recursion_depth: int
    large_file_threshold_mb: int
    file_operation_timeout: int
    max_error_display: int
    dedup_log_interval: int

    def validate(self) -> None:
        """
        Raises:
            ConfigValidationError: If any limit is not positive.
        """
        for name in ("max_recursion_depth", "large_file_threshold_mb", "file_operation_timeout",
                     "max_error_display", "dedup_log_interval"):
            value = getattr(self, name)
            if value <= 0:
                raise ConfigValidationError(f"limits.{name} must be positive, got {value}")


@dataclass(frozen=True)
class ResumeConfig:
    """Accepted-progress commit cadence ([resume] of conductor.toml)."""

    save_interval: int

    def validate(self) -> None:
        """
        Raises:
            ConfigValidationError: If save_interval is negative.
        """
        if self.save_interval < 0:
            raise ConfigValidationError(
                f"resume.save_interval must be non-negative, got {self.save_interval}"
            )


@dataclass(frozen=True)
class HeartbeatConfig:
    """Progress-state rewrite cadence ([heartbeat] of conductor.toml)."""

    interval_sec: int

    def validate(self) -> None:
        """
        Raises:
            ConfigValidationError: If the timer interval is negative.
        """
        if self.interval_sec < 0:
            raise ConfigValidationError(
                f"heartbeat.interval_sec must be non-negative, got {self.interval_sec}"
            )


@dataclass(frozen=True)
class ResilienceConfig:
    """Consecutive-failure circuit breaker settings ([resilience] of conductor.toml)."""

    max_consecutive_failures: int
    max_failure_ratio: float
    fail_on_any_error: bool = False

    def validate(self) -> None:
        """
        Raises:
            ConfigValidationError: If max_consecutive_failures is negative,
                or max_failure_ratio is outside [0.0, 1.0].
        """
        if self.max_consecutive_failures < 0:
            raise ConfigValidationError(
                f"max_consecutive_failures must be non-negative, got {self.max_consecutive_failures}"
            )
        if not 0.0 <= self.max_failure_ratio <= 1.0:
            raise ConfigValidationError(
                f"max_failure_ratio must be between 0.0 and 1.0, got {self.max_failure_ratio}"
            )


@dataclass(frozen=True)
class ValidationConfig:
    """
    Model-reply sanity check settings.

    Thresholds, latin_text_policy, and save_rejected_replies come from
    [validation] of conductor.toml; allowed_scripts comes from [validation]
    of llm.toml (travels with the language pair in the profile).
    """

    enabled: bool
    max_length_ratio: float
    max_length_slack: int
    latin_text_policy: str
    save_rejected_replies: bool = False
    allowed_scripts: Tuple[str, ...] = ()
    check_tag_nesting: bool = DEFAULT_VALIDATION_CHECK_TAG_NESTING
    void_tags: Tuple[str, ...] = DEFAULT_VALIDATION_VOID_TAGS

    def validate(self) -> None:
        """
        Raises:
            ConfigValidationError: If max_length_ratio or max_length_slack
                is negative, latin_text_policy is not a recognized value, or
                allowed_scripts or void_tags contains an invalid name.
        """
        if self.max_length_ratio < 0:
            raise ConfigValidationError(
                f"max_length_ratio must be non-negative, got {self.max_length_ratio}"
            )
        if self.max_length_slack < 0:
            raise ConfigValidationError(
                f"max_length_slack must be non-negative, got {self.max_length_slack}"
            )
        if self.latin_text_policy not in VALID_LATIN_POLICIES:
            raise ConfigValidationError(
                f"latin_text_policy must be one of {VALID_LATIN_POLICIES}, got '{self.latin_text_policy}'"
            )
        unknown = [name for name in self.allowed_scripts if name not in VALID_ALLOWED_SCRIPTS]
        if unknown:
            raise ConfigValidationError(
                f"allowed_scripts contains unknown name(s) {unknown!r}; "
                f"known: {VALID_ALLOWED_SCRIPTS}"
            )
        validate_void_tag_names(self.void_tags)


def _reject_legacy_profile(document: Mapping[str, Any], source: str) -> None:
    """Reject removed profile fields without interpreting or exposing their values."""
    paths = []
    for stage in ("translation", "verification"):
        raw = document.get(stage)
        if not isinstance(raw, Mapping):
            continue
        prompts = raw.get("prompts")
        if isinstance(prompts, Mapping):
            for key in (("strict", "style") if stage == "translation" else ("edit",)):
                if key in prompts:
                    paths.append(f"{stage}.prompts.{key}")
        sampling = raw.get("sampling")
        if isinstance(sampling, Mapping):
            paths.extend(f"{stage}.sampling.{key}" for key in sampling if key not in VALID_API_TYPES)
    if paths:
        raise ConfigValidationError(f"Invalid {source}: removed legacy settings: {', '.join(paths)}. {PROFILE_MIGRATION_HINT}")


@dataclass(frozen=True)
class ConfigData:
    """
    Complete, validated configuration of a run.

    Holds data and invariants only; files are read by ConfigFileLoader and
    turned into objects by from_toml().
    """

    translation: StageConfig
    verification: StageConfig
    preflight: PreflightConfig
    limits: LimitsConfig
    heartbeat: HeartbeatConfig
    resume: ResumeConfig
    resilience: ResilienceConfig
    validation: ValidationConfig
    processing: ContentRules
    profile_name: str
    profile_description: str
    log_level: str
    log_dir: str
    log_retention_days: int
    log_extended_diagnostic: bool
    cache_enabled: bool
    cache_dir: str
    cache_max_size: int
    cache_expiry_days: int
    cache_auto_save_interval: int
    glossary_patterns_cache_max_size: int
    value_deduplication_enabled: bool

    @property
    def translation_api(self) -> APIConfig:
        """Endpoint selected for translation."""
        return self.translation.api

    @property
    def verification_api(self) -> APIConfig:
        """Endpoint selected for verification."""
        return self.verification.api

    def require_ready(self) -> None:
        """Check both stages of a profile without contacting their endpoints."""
        errors = []
        for name, stage in ((OPERATION_TRANSLATION, self.translation), (OPERATION_VERIFICATION, self.verification)):
            try:
                stage.require_ready(name)
            except ConfigValidationError as exc:
                errors.append(str(exc))
        if errors:
            raise ConfigValidationError("\n".join(errors))

    @property
    def is_debug_mode(self) -> bool:
        """True when the log level enables debug diagnostics."""
        return self.log_level in DEBUG_LOG_LEVELS

    @classmethod
    def from_toml(
        cls,
        llm_doc: Mapping[str, Any],
        conductor_doc: Mapping[str, Any],
        base_dir: Optional[str] = None,
        environ: Optional[Mapping[str, str]] = None,
        llm_source: Optional[str] = None,
        conductor_source: Optional[str] = None,
        *, require_api_key: bool = True,
    ) -> 'ConfigData':
        """
        Build a validated configuration from the two parsed TOML documents.

        Absent keys take their schema defaults; unknown keys and wrongly
        typed values are errors.

        Args:
            llm_doc: Parsed llm.toml.
            conductor_doc: Parsed conductor.toml.
            base_dir: Directory that relative [logging].dir and [cache].dir
                are resolved from (the directory of conductor.toml); None
                leaves them relative to the working directory.
            environ: Environment for key_env lookups; os.environ by default.
            llm_source: File name of llm_doc for error messages.
            conductor_source: File name of conductor_doc for error messages.
            require_api_key: Require credentials; false for offline commands.

        Returns:
            The validated configuration.

        Raises:
            ConfigValidationError: On a schema violation or a broken invariant.
        """
        _reject_legacy_profile(llm_doc, llm_source or LLM_CONFIG_FILENAME)
        llm = LLM_SCHEMA.resolve(llm_doc, llm_source)
        conductor = CONDUCTOR_SCHEMA.resolve(conductor_doc, conductor_source)
        env = os.environ if environ is None else environ

        cache = conductor["cache"]
        data = cls(
            translation=StageConfig.from_sections(OPERATION_TRANSLATION, llm, env),
            verification=StageConfig.from_sections(OPERATION_VERIFICATION, llm, env),
            preflight=PreflightConfig(**llm["preflight"]),
            limits=LimitsConfig(**conductor["limits"]),
            heartbeat=HeartbeatConfig(**conductor["heartbeat"]),
            resume=ResumeConfig(**conductor["resume"]),
            resilience=ResilienceConfig(**conductor["resilience"]),
            processing=ContentRules(**llm["processing"]),
            validation=ValidationConfig(
                **conductor["validation"],
                allowed_scripts=tuple(llm["validation"]["allowed_scripts"]),
            ),
            profile_name=llm["meta"]["name"],
            profile_description=llm["meta"]["description"],
            log_level=conductor["logging"]["level"].upper(),
            log_dir=cls._resolve_dir(conductor["logging"]["dir"], base_dir),
            log_retention_days=conductor["logging"]["retention_days"],
            log_extended_diagnostic=conductor["logging"]["extended_diagnostic"],
            cache_enabled=cache["enabled"],
            cache_dir=cls._resolve_dir(cache["dir"], base_dir),
            cache_max_size=cache["max_size"],
            cache_expiry_days=cache["expiry_days"],
            cache_auto_save_interval=cache["auto_save_interval"],
            glossary_patterns_cache_max_size=cache["glossary_patterns_max_size"],
            value_deduplication_enabled=conductor["dedup"]["enabled"],
        )
        data.validate(require_api_key=require_api_key)
        return data

    @staticmethod
    def _resolve_dir(path: str, base_dir: Optional[str]) -> str:
        """Anchor a relative directory at base_dir; empty paths stay empty for validate()."""
        if not path or base_dir is None or os.path.isabs(path):
            return path
        return os.path.normpath(os.path.join(base_dir, path))

    def validate(self, *, require_api_key: bool = True) -> None:
        """
        Check every invariant of the configuration.

        Args:
            require_api_key: Require credentials for commands that may use endpoints.

        Raises:
            ConfigValidationError: On the first broken invariant.
        """
        for endpoint in (self.translation_api, self.verification_api):
            endpoint.validate(require_api_key=require_api_key)
            if RESOURCE_KEY_MARKER in endpoint.system_prompt:
                raise ConfigValidationError(
                    f"{RESOURCE_KEY_MARKER} belongs in the user prompt; "
                    f"the system prompt is shared by every leaf"
                )

        for stage in (self.translation, self.verification):
            stage.openai.validate()
            stage.ollama.validate()

        self._validate_stop_limits()
        self.preflight.validate()
        self.limits.validate()
        self.heartbeat.validate()
        self.resume.validate()
        self.resilience.validate()
        self.validation.validate()

        if self.log_level not in VALID_LOG_LEVELS:
            raise ConfigValidationError(
                f"log level must be one of {VALID_LOG_LEVELS}, got '{self.log_level}'")

        if self.log_retention_days < 1:
            raise ConfigValidationError(
                f"log_retention_days must be at least 1, got {self.log_retention_days}")

        if self.cache_max_size <= 0:
            raise ConfigValidationError(f"cache_max_size must be positive, got {self.cache_max_size}")

        if self.cache_expiry_days <= 0:
            raise ConfigValidationError(f"cache_expiry_days must be positive, got {self.cache_expiry_days}")

        if self.cache_auto_save_interval < 0:
            raise ConfigValidationError(
                f"cache_auto_save_interval must be non-negative, got {self.cache_auto_save_interval}"
            )

        if self.glossary_patterns_cache_max_size <= 0:
            raise ConfigValidationError(
                f"glossary_patterns_max_size must be positive, got {self.glossary_patterns_cache_max_size}"
            )

        if not self.cache_dir:
            raise ConfigValidationError("cache_dir cannot be empty")

        if not self.log_dir:
            raise ConfigValidationError("log_dir cannot be empty")

    def _validate_stop_limits(self) -> None:
        """
        Reject stop lists longer than the OpenAI API accepts.

        The cap is a property of the endpoint type, so it is checked here
        rather than in SamplingConfig, which does not know its endpoint.
        Ollama has no such limit.

        Raises:
            ConfigValidationError: If an 'openai' endpoint is paired with more
                than MAX_OPENAI_STOP_SEQUENCES stop sequences.
        """
        pairs = (
            (self.translation_api, 'translation stop', self.translation.sampling),
            (self.verification_api, 'verification stop', self.verification.sampling),
        )
        for api, key, translation_config in pairs:
            if api.api_type == 'openai' and len(translation_config.stop) > MAX_OPENAI_STOP_SEQUENCES:
                raise ConfigValidationError(
                    f"{key} has {len(translation_config.stop)} sequences; "
                    f"api_type='openai' allows at most {MAX_OPENAI_STOP_SEQUENCES}"
                )


@dataclass(frozen=True)
class RunOverrides:
    """
    Command-line values that replace conductor.toml settings for one run.

    None leaves the file value in place - the command line wins only where
    it says something (CLI > files > defaults).
    """

    log_level: Optional[str] = None
    cache_enabled: Optional[bool] = None
    cache_dir: Optional[str] = None

    def apply(self, data: ConfigData, *, require_api_key: bool = True) -> ConfigData:
        """
        Build a configuration with the overridden values.

        Args:
            data: Configuration loaded from the files.
            require_api_key: Preserve credential validation except for offline commands.

        Returns:
            A new validated ConfigData; data itself when nothing is overridden.

        Raises:
            ConfigValidationError: If an overridden value breaks an invariant.
        """
        changes: Dict[str, Any] = {}
        if self.log_level is not None:
            changes['log_level'] = self.log_level.upper()
        if self.cache_enabled is not None:
            changes['cache_enabled'] = self.cache_enabled
        if self.cache_dir is not None:
            changes['cache_dir'] = os.path.abspath(self.cache_dir)
        if not changes:
            return data

        overridden = replace(data, **changes)
        overridden.validate(require_api_key=require_api_key)
        return overridden


class RuntimeConfigFactory:
    """
    Turns ConfigData into the flat runtime dictionaries of the API call.

    Every call returns a new dictionary without touching shared state.
    """

    def __init__(self, config_data: ConfigData):
        self.config_data = config_data

    @property
    def processing(self) -> ContentRules:
        """Content rules of this model profile, shared by both stages."""
        return self.config_data.processing

    def _build(self, stage: StageConfig) -> dict:
        """Flatten a stage into the runtime dictionary used by the shared leaf pipeline."""
        api, sampling = stage.api, stage.sampling
        return {
            'api_url': api.url,
            'api_type': api.api_type,
            'api_key': api.api_key,
            'api_timeout': api.timeout,
            'max_retries': api.max_retries,
            'retry_backoff_factor': api.retry_backoff_factor,
            'model': api.model,
            'allowed_scripts': self.config_data.validation.allowed_scripts,
            'processing': self.processing,
            'system_prompt': api.system_prompt,
            'keep_alive': api.keep_alive,
            'max_tokens_param': api.max_tokens_param,
            'prompt': stage.user_prompt,
            'temp': sampling.temp,
            'num_predict': sampling.num_predict,
            'num_ctx': sampling.num_ctx,
            'top_p': sampling.top_p,
            'top_k': sampling.top_k,
            'repeat_penalty': sampling.repeat_penalty,
            'frequency_penalty': sampling.frequency_penalty,
            'presence_penalty': sampling.presence_penalty,
            'stop': list(sampling.stop),
            'omit_parameters': list(sampling.omit_parameters),
        }

    def get_stage_config(self, operation: str) -> dict:
        """Build a fresh runtime dictionary for a configured stage.

        Args:
            operation: Translation or verification operation constant.

        Returns:
            The selected stage and transport's runtime dictionary.

        Raises:
            ConfigValidationError: The operation is unknown or language markers remain.
        """
        stages = {OPERATION_TRANSLATION: self.config_data.translation,
                  OPERATION_VERIFICATION: self.config_data.verification}
        if operation not in stages:
            raise ConfigValidationError(f"Unknown pipeline operation: {operation}")
        stage = stages[operation]
        stage.require_ready(operation)
        return self._build(stage)
