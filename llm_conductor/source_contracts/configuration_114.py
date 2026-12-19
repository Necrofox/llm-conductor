"""Released v1.1.4 effective configuration and runtime settings semantics, isolated for explicit migration."""

import os
from dataclasses import dataclass, replace
from typing import Any, Dict, Mapping, Optional, Tuple

from llm_conductor.exceptions import ConfigValidationError
from llm_conductor.source_contracts.constants_114 import (
    DEBUG_LOG_LEVELS,
    DEFAULT_MAX_TOKENS_PARAM,
    MAX_OPENAI_STOP_SEQUENCES,
    MAX_TEMPERATURE,
    MAX_TOP_P,
    MIN_TEMPERATURE,
    MIN_TOP_P,
    MODE_STRICT,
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
from llm_conductor.source_contracts.schema_114 import CONDUCTOR_SCHEMA, LLM_SCHEMA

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

    def validate(self) -> None:
        """
        Check the endpoint invariants.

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

        if self.api_type == 'openai' and not self.api_key:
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
class TranslationConfig:
    """Prompt and sampling parameters of one mode (strict, style or verification)."""

    prompt: str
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
    def from_sections(cls, prompt: str, mode: SectionValues, shared: SectionValues) -> 'TranslationConfig':
        """
        Build a mode from its own sampling table and the table shared between modes.

        Args:
            prompt: User prompt of the mode.
            mode: Resolved per-mode sampling (temperature, top_p, top_k,
                repeat_penalty, num_predict, num_ctx).
            shared: Resolved shared sampling (frequency_penalty,
                presence_penalty, stop, omit_parameters); may be the same table as mode.

        Returns:
            The mode configuration (not yet validated).
        """
        return cls(
            prompt=prompt,
            temp=mode["temperature"],
            num_predict=mode["num_predict"],
            num_ctx=mode["num_ctx"],
            top_p=mode["top_p"],
            top_k=mode["top_k"],
            repeat_penalty=mode["repeat_penalty"],
            frequency_penalty=shared["frequency_penalty"],
            presence_penalty=shared["presence_penalty"],
            stop=shared["stop"],
            omit_parameters=tuple(shared["omit_parameters"]),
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

    interval: int
    interval_sec: int

    def validate(self) -> None:
        """
        Raises:
            ConfigValidationError: If either interval is negative.
        """
        if self.interval < 0:
            raise ConfigValidationError(
                f"heartbeat.interval must be non-negative, got {self.interval}"
            )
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

    def validate(self) -> None:
        """
        Raises:
            ConfigValidationError: If max_length_ratio or max_length_slack
                is negative, latin_text_policy is not a recognized value, or
                allowed_scripts contains an unknown writing-system name.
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


@dataclass(frozen=True)
class ConfigData:
    """
    Complete, validated configuration of a run.

    Holds data and invariants only; files are read by ConfigFileLoader and
    turned into objects by from_toml().
    """

    translation_api: APIConfig
    verification_api: APIConfig
    translation_strict: TranslationConfig
    translation_style: TranslationConfig
    verification: TranslationConfig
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

        Returns:
            The validated configuration.

        Raises:
            ConfigValidationError: On a schema violation or a broken invariant.
        """
        llm = LLM_SCHEMA.resolve(llm_doc, llm_source)
        conductor = CONDUCTOR_SCHEMA.resolve(conductor_doc, conductor_source)
        env = os.environ if environ is None else environ

        cache = conductor["cache"]
        data = cls(
            translation_api=APIConfig.from_section(
                llm["translation.api"], llm["translation.prompts"]["system"], env),
            verification_api=APIConfig.from_section(
                llm["verification.api"], llm["verification.prompts"]["system"], env),
            translation_strict=TranslationConfig.from_sections(
                llm["translation.prompts"]["strict"], llm["translation.sampling.strict"],
                llm["translation.sampling"]),
            translation_style=TranslationConfig.from_sections(
                llm["translation.prompts"]["style"], llm["translation.sampling.style"],
                llm["translation.sampling"]),
            verification=TranslationConfig.from_sections(
                llm["verification.prompts"]["edit"], llm["verification.sampling"],
                llm["verification.sampling"]),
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
        data.validate()
        return data

    @staticmethod
    def _resolve_dir(path: str, base_dir: Optional[str]) -> str:
        """Anchor a relative directory at base_dir; empty paths stay empty for validate()."""
        if not path or base_dir is None or os.path.isabs(path):
            return path
        return os.path.normpath(os.path.join(base_dir, path))

    def validate(self) -> None:
        """
        Check every invariant of the configuration.

        Raises:
            ConfigValidationError: On the first broken invariant.
        """
        for endpoint in (self.translation_api, self.verification_api):
            endpoint.validate()
            if RESOURCE_KEY_MARKER in endpoint.system_prompt:
                raise ConfigValidationError(
                    f"{RESOURCE_KEY_MARKER} belongs in the user prompt; "
                    f"the system prompt is shared by every leaf"
                )

        for mode in (self.translation_strict, self.translation_style, self.verification):
            mode.validate()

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
        rather than in TranslationConfig, which does not know its endpoint.
        Ollama has no such limit.

        Raises:
            ConfigValidationError: If an 'openai' endpoint is paired with more
                than MAX_OPENAI_STOP_SEQUENCES stop sequences.
        """
        pairs = (
            (self.translation_api, 'translation stop', self.translation_strict),
            (self.translation_api, 'translation stop', self.translation_style),
            (self.verification_api, 'verification stop', self.verification),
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

    def apply(self, data: ConfigData) -> ConfigData:
        """
        Build a configuration with the overridden values.

        Args:
            data: Configuration loaded from the files.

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
        overridden.validate()
        return overridden


class RuntimeConfigFactory:
    """
    Turns ConfigData into the flat runtime dictionaries of the API call.

    Every call returns a new dictionary, so callers may extend it (the
    entry point adds 'mode') without touching shared state.
    """

    def __init__(self, config_data: ConfigData):
        self.config_data = config_data

    @property
    def processing(self) -> ContentRules:
        """Content rules of this model profile, shared by both stages."""
        return self.config_data.processing

    def _build(self, api: APIConfig, sampling: TranslationConfig) -> dict:
        """Flatten one endpoint and one mode into the runtime_config contract of call_model_api()."""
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
            'prompt': sampling.prompt,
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

    def get_translation_config_for_mode(self, mode: str) -> dict:
        """
        Runtime configuration of the translation stage.

        Args:
            mode: MODE_STRICT; any other value selects the style mode.

        Returns:
            A new runtime_config dictionary.
        """
        if mode == MODE_STRICT:
            trans_config = self.config_data.translation_strict
        else:
            trans_config = self.config_data.translation_style
        return self._build(self.config_data.translation_api, trans_config)

    def get_verification_config(self) -> dict:
        """
        Runtime configuration of the verification stage.

        Returns:
            A new runtime_config dictionary.
        """
        return self._build(self.config_data.verification_api, self.config_data.verification)
