# -*- coding: utf-8 -*-
"""
Logger ABC and the narrow Protocol interfaces components depend on.

Members a component only reads are declared as read-only properties: a
plain attribute and a @property both satisfy them, so the Config facade can
expose its fields as delegating properties and test doubles can use plain
attributes.
"""
import re
from abc import ABC, abstractmethod
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    runtime_checkable,
)

from llm_conductor.constants import DEFAULT_CONTENT_IDENTITY
from llm_conductor.core.progress_types import (
    CacheWriteObligation,
    FileStageHeader,
    ResumeAuditStage,
    StoredLeaf,
    WorkLeaf,
)

if TYPE_CHECKING:
    import sqlite3

    from llm_conductor.l10n.native_request import NativeLeafRequest
    from llm_conductor.migration_exchange import WorkEffects, WorkJob, WorkRefusal


# ============================================================================
# LOGGING INTERFACE (Logger ABC)
# ============================================================================
class Logger(ABC):
    """Abstract base class of the logging subsystem."""

    @abstractmethod
    def trace(self, message: str) -> None:
        """Finest diagnostic level; written only when extended diagnostics are on."""

    @abstractmethod
    def debug(self, message: str) -> None:
        pass

    @abstractmethod
    def info(self, message: str) -> None:
        pass

    @abstractmethod
    def warning(self, message: str) -> None:
        pass

    @abstractmethod
    def error(self, message: str, include_traceback: bool = False) -> None:
        pass

# ============================================================================
# API CONFIGURATION PROTOCOLS
# ============================================================================
@runtime_checkable
class APIEndpointProtocol(Protocol):
    """Minimal description of one API endpoint, used by the API clients."""

    @property
    def url(self) -> str: ...
    @property
    def api_type(self) -> str: ...
    @property
    def model(self) -> str: ...
    @property
    def timeout(self) -> int: ...
    @property
    def max_retries(self) -> int: ...
    @property
    def retry_backoff_factor(self) -> float: ...

@runtime_checkable
class APIConfigProtocol(APIEndpointProtocol, Protocol):
    """Endpoint description together with its system prompt and key."""

    @property
    def system_prompt(self) -> str: ...
    @property
    def api_key(self) -> Optional[str]: ...
    @property
    def max_tokens_param(self) -> str: ...

    def validate(self) -> None: ...

# ============================================================================
# METRICS PROTOCOL
# ============================================================================
@runtime_checkable
class MetricsProtocol(Protocol):
    """Thread-safe collector of API request metrics."""

    def update(self, operation_type: str, duration: float, failed: bool,
               prompt_tokens: int = 0, completion_tokens: int = 0,
               failure_kind: Optional[str] = None) -> None: ...

    def record_rejection(self, operation_type: str) -> None: ...

    def get_snapshot(self) -> dict: ...


@runtime_checkable
class LeafOutcomeRecorderProtocol(Protocol):
    """Per-leaf stage outcomes for run reports and verify-skip."""

    def set_active_file(self, relative_path: str) -> None: ...
    def active_file(self) -> Optional[str]: ...
    def note_sidecar_missing(self) -> bool: ...
    def sidecar_was_merged(self) -> bool: ...  # active file only
    def mark_translation_started(self) -> None: ...
    def record(self, leaf_path: str, stage: str, record: Any) -> None: ...
    def replace_translation_records(self, records: Mapping[str, Any]) -> None: ...
    def get_translation_record(self, leaf_path: str) -> Any: ...
    def is_translation_degraded(self, leaf_path: str) -> bool: ...
    def merge_sidecar(self, relative_path: str, payload: dict) -> None: ...
    def file_sidecar_dict(self, relative_path: str) -> dict: ...
    def aggregates(self) -> dict: ...
    def has_untreated_error(self) -> bool: ...
    def build_run_report(self) -> dict: ...
    def banner_lines(self) -> List[str]: ...


@runtime_checkable
class UsageLedgerProtocol(Protocol):
    """Per-attempt token usage for cost-estimation exports."""

    def record_attempt(
        self,
        *,
        provider: str,
        model: str,
        stage: str,
        attempt: int,
        outcome: str,
        prompt_tokens: Optional[int] = None,
        completion_tokens: Optional[int] = None,
        failure_kind: Optional[str] = None,
        usage_unknown: bool = False,
    ) -> int: ...

    def record_non_api(self, stage: str, kind: str, count: int = 1) -> None: ...
    def mark_attempt_rejected(
        self,
        attempt_id: int,
        *,
        failure_kind: Optional[str] = None,
    ) -> bool: ...
    def stage_token_totals(self) -> dict: ...
    def stage_activity(self) -> dict: ...
    def build_export(self) -> dict: ...

# ============================================================================
# FILE OPERATIONS
# ============================================================================
class EvidenceReaderProtocol(Protocol):
    """Read physical file evidence without allowing publication or removal."""

    def file_digest(self, path: str) -> str: ...
    def read_regular_bytes(self, file_path: str, max_retries: int = 3,
                           retry_delay: float = 1.0) -> tuple[bytes, tuple[int, int] | None]: ...


@runtime_checkable
class FileOperationsProtocol(EvidenceReaderProtocol, Protocol):
    """
    File operations used by the managers and the entry point.

    Describes the public surface of FileOperations (llm_conductor/core/io.py).
    """

    @property
    def large_file_threshold_mb(self) -> int: ...

    def open_sqlite(self, path: str, *, readonly: bool = False) -> 'sqlite3.Connection': ...
    def write_binary_atomic(self, path: str, writer: Callable[[str], None]) -> None: ...
    def create_directory(self, path: str) -> None: ...
    def move_directory(self, source: str, destination: str) -> None: ...
    def copy_file(self, source: str, destination: str) -> None: ...
    def remove_path(self, path: str) -> None: ...

    def read_json(self, file_path: str) -> dict: ...
    def read_text_with_retry(self, file_path: str, encoding: str = 'utf-8',
                              max_retries: int = 3, retry_delay: float = 1.0) -> str: ...
    def write_json_atomic(self, file_path: str, data: dict, encoding: str = 'utf-8', *,
                          sync: bool = True, on_written: Optional[Callable[[int], None]] = None,
                          use_timeout: bool = True) -> None: ...
    def write_text_atomic(self, file_path: str, data: str, encoding: str = 'utf-8', *,
                          sync: bool = True, on_written: Optional[Callable[[int], None]] = None) -> None: ...
    def write_guarded_text_atomic(self, file_path: str, data: str,
                                   check_destination: Callable[[str], None], *,
                                   before_commit: Callable[[], None]) -> None: ...
    def write_fallback(self, path: str, data: dict | str, *, sync: bool) -> None: ...
    def write_json_with_retry(self, file_path: str, data: dict,
                               max_retries: int = 3, retry_delay: float = 1.0, *,
                               sync: bool = True, on_written: Optional[Callable[[int], None]] = None) -> bool: ...
    def write_text_with_retry(self, file_path: str, data: str,
                               max_retries: int = 3, retry_delay: float = 1.0, *,
                               sync: bool = True, on_written: Optional[Callable[[int], None]] = None) -> bool: ...


class AccessProtocol(Protocol):
    """Platform access checks used by atomic publication."""

    def capture(self, path: str) -> dict[str, Any]: ...
    def private(self, access: Mapping[str, Any]) -> bool: ...
    def apply(self, path: str, access: Mapping[str, Any]) -> None: ...
    def create(self, path: str, *, directory: bool = False) -> int: ...


class ProtectedFileProtocol(FileOperationsProtocol, Protocol):
    """IO boundary for recoverable migration of ordinary files and snapshots."""

    def check_publication_access(self, path: str, access: dict[str, Any] | None) -> None: ...
    def write_private_bytes(self, path: str, data: bytes) -> None: ...
    def closed_directory(self, path: str, *, exclusive: bool = False) -> None: ...
    def protected_copy(self, source: str, path: str, access: dict[str, Any] | None,
                       check: Callable[[], None], *, exclusive: bool) -> None: ...
    def remove_regular(self, path: str) -> None: ...
    def create_text_if_absent(self, file_path: str, data: str) -> bool: ...


class WorkMigrationProtocol(Protocol):
    """Plan the entire work selection offline without installing any effects."""

    def plan(self, jobs: tuple['WorkJob', ...]) -> 'tuple[WorkEffects, ...] | WorkRefusal':
        """Return one decision per supplied job in order, or refuse the whole batch."""
        ...


class ResumeAuditSourceProtocol(Protocol):
    """Read accepted stages and the whole work from one snapshot."""

    @property
    def unimported_legacy(self) -> bool: ...
    @property
    def legacy_only(self) -> bool: ...

    def fetch(self, relative_path: str, stage: str) -> ResumeAuditStage: ...
    def read_work(self) -> List[WorkLeaf]: ...


class ProgressStorageProtocol(Protocol):
    """Accepted-progress operations used by a stage; no SQL or lifecycle API."""

    @property
    def db_path(self) -> str: ...

    def fetch_file_stage(self, relative_path: str, stage: str) -> Optional[FileStageHeader]: ...
    def fetch_leaves(self, relative_path: str, stage: str) -> Dict[str, StoredLeaf]: ...
    def replace_file_stage(self, relative_path: str, stage: str) -> None: ...
    def complete_file_stage(self, header: FileStageHeader) -> None: ...
    def mark_published(self, relative_path: str, stage: str) -> None: ...
    def is_view_stale(self, relative_path: str, stage: str) -> bool: ...
    def write_stage_changes(self, header: FileStageHeader,
                            upserts: Mapping[str, StoredLeaf], deletes: Sequence[str]) -> None: ...


@runtime_checkable
class HasLogger(Protocol):
    """Component with a logger."""

    @property
    def logger(self) -> Logger: ...

@runtime_checkable
class HasDebugMode(Protocol):
    """Component aware of the debug mode."""

    @property
    def is_debug_mode(self) -> bool: ...

@runtime_checkable
class RuntimeValidationProtocol(HasLogger, HasDebugMode, Protocol):
    """Logging used by validation of an already assembled runtime profile."""


@runtime_checkable
class HasFileOps(Protocol):
    """Component with file operations."""

    @property
    def file_ops(self) -> FileOperationsProtocol: ...

# ============================================================================
# CACHE MANAGER PROTOCOLS
# ============================================================================
@runtime_checkable
class CacheWriteObserverProtocol(Protocol):
    """Durable registration of actual cache file writes."""

    def prepare_cache_write(self, directory: str, operation: str, entries: Mapping[str, Any]) -> None: ...
    def confirm_cache_write(self, directory: str, operation: str, entries: Mapping[str, Any]) -> None: ...


class CacheCleanupStoreProtocol(Protocol):
    """Persistent write intentions and outstanding cache cleanup."""

    def cache_obligations(self) -> List[CacheWriteObligation]: ...
    def finish_cache_obligation(self, obligation: CacheWriteObligation, *, written: bool = False) -> None: ...


class RequestIdentityProtocol(Protocol):
    """Pure full-request keys and diagnostic fingerprints."""

    def create_cache_key(self, operation_type: str, model: str, system_prompt: str,
                          enhanced_prompt: str,  value: str,
                          sampling_identity: str, *, api_url: str = '',
                          allowed_scripts: Tuple[str, ...] = (),
                          content_identity: Tuple[str, str] = DEFAULT_CONTENT_IDENTITY,
                          resource_key: Optional[str] = None) -> str: ...
    def compute_fingerprints(self, operation_type: str, model: str, system_prompt: str,
                              prompt_template: str, hints_text: str, glossary_string: str,
                               sampling_identity: str, *, api_url: str = '',
                              allowed_scripts: Tuple[str, ...] = (),
                              content_identity: Tuple[str, str] = DEFAULT_CONTENT_IDENTITY,
                              resource_key: Optional[str] = None) -> dict: ...


@runtime_checkable
class CacheManagerProtocol(RequestIdentityProtocol, Protocol):
    """
    Public surface of the disk cache of model replies.

    Describes CacheManager (llm_conductor/core/cache.py) to the extent used by
    RecursiveProcessor, ShutdownManager and the entry point (ISP). The
    manager receives its FileOperations once, through CacheConfigProtocol.
    """
    def get(self, cache_type: str, cache_key: str, *,
            decode: Optional[Callable[[Any], Optional[str]]] = None) -> Optional[Any]: ...
    def set(self, cache_type: str, cache_key: str, value: Any,
            metadata: Optional[dict] = None, source_value: Optional[str] = None) -> None: ...
    def delete(self, operation_type: str, key: str) -> bool: ...
    def load(self, cache_type: str) -> bool: ...
    def save(self, cache_type: str) -> bool: ...
    def bind_review(self, observer: Optional[CacheWriteObserverProtocol]) -> None: ...
    def diagnose_miss(self, cache_type: str, value: str, fingerprints: dict) -> str: ...
    def print_stats(self, cache_type: str) -> None: ...
    def get_stats(self, cache_type: str) -> dict: ...

@runtime_checkable
class CircuitBreakerProtocol(Protocol):
    """
    Thread-safe tracker of consecutive model-call failures per operation type.

    Describes ConsecutiveFailureTracker (llm_conductor/core/circuit_breaker.py) to the
    extent used by RecursiveProcessor (ISP).
    """
    def record_success(self, operation_type: str) -> None: ...
    def record_failure(self, operation_type: str) -> bool: ...
    def is_tripped(self, operation_type: str) -> bool: ...

@runtime_checkable
class ValidationConfigProtocol(Protocol):
    """
    Settings of the model-reply sanity checks.

    Thresholds, latin_text_policy, and save_rejected_replies come from
    conductor.toml [validation]; allowed_scripts from llm.toml [validation].
    """

    @property
    def enabled(self) -> bool: ...
    @property
    def max_length_ratio(self) -> float: ...
    @property
    def max_length_slack(self) -> int: ...
    @property
    def latin_text_policy(self) -> str: ...
    @property
    def save_rejected_replies(self) -> bool: ...
    @property
    def allowed_scripts(self) -> Tuple[str, ...]: ...
    @property
    def check_tag_nesting(self) -> bool: ...
    @property
    def void_tags(self) -> Tuple[str, ...]: ...

@runtime_checkable
class GlossaryPatternCacheProtocol(Protocol):
    """
    Public surface of the cache of compiled glossary regexes.

    Describes GlossaryPatternCache (llm_conductor/core/cache.py) to the extent used by
    LinguisticContext and Config.print_glossary_cache_stats() (ISP).
    """
    def get_or_compile(self, term: str, use_word_boundaries: bool = True) -> re.Pattern: ...
    def get_stats(self) -> dict: ...

# ============================================================================
# MANAGER CONFIGURATION PROTOCOLS
# ============================================================================
@runtime_checkable
class CacheConfigProtocol(Protocol):
    """Settings and services CacheManager reads once in its constructor."""

    @property
    def logger(self) -> Logger: ...
    @property
    def is_debug_mode(self) -> bool: ...
    @property
    def cache_enabled(self) -> bool: ...
    @property
    def cache_max_size(self) -> int: ...
    @property
    def cache_expiry_days(self) -> int: ...
    @property
    def cache_auto_save_interval(self) -> int: ...
    @property
    def cache_dir(self) -> str: ...
    @property
    def file_ops(self) -> FileOperationsProtocol: ...

@runtime_checkable
class GlossaryConfigProtocol(Protocol):
    """Settings used by glossary term matching."""

    @property
    def glossary_patterns_cache(self) -> GlossaryPatternCacheProtocol: ...
    @property
    def is_debug_mode(self) -> bool: ...

# ============================================================================
# PROCESSOR CONFIGURATION PROTOCOL
# ============================================================================
@runtime_checkable
class LinguisticAnalyzerProtocol(Protocol):
    """Key-path hint lookup used when assembling a leaf request."""

    def analyze(self, key_path: Any, value: str) -> Sequence[Any]: ...


@runtime_checkable
class ContentRulesProtocol(Protocol):
    """String eligibility and protected-fragment policy shared by both stages."""

    @property
    def mask_pattern(self) -> str: ...
    @property
    def identity(self) -> Tuple[str, str]: ...

    def accepts(self, text: str) -> bool: ...
    def eligibility_text(self, text: str) -> str: ...
    def protected_spans(self, text: str) -> List[Tuple[int, int]]: ...
    def protected_fragments(self, text: str) -> List[str]: ...


class RequestPreparationConfigProtocol(HasLogger, HasDebugMode, Protocol):
    """Services used to assemble a request without running the processor."""

    @property
    def glossary_patterns_cache(self) -> GlossaryPatternCacheProtocol: ...
    @property
    def validation(self) -> ValidationConfigProtocol: ...


class PublicationConfigProtocol(RequestPreparationConfigProtocol, HasFileOps, Protocol):
    """Read-only services needed to prove publication candidates."""

    @property
    def max_recursion_depth(self) -> int: ...
    @property
    def processing(self) -> ContentRulesProtocol: ...
    @property
    def request_identity(self) -> RequestIdentityProtocol: ...


class VerificationInputConfigProtocol(HasLogger, HasFileOps, Protocol):
    """Read inputs and merge file-scoped translation provenance."""

    @property
    def leaf_outcomes(self) -> LeafOutcomeRecorderProtocol: ...
    @property
    def validation(self) -> ValidationConfigProtocol: ...
    @property
    def max_recursion_depth(self) -> int: ...


class ResumeAuditConfigProtocol(
    RequestPreparationConfigProtocol, VerificationInputConfigProtocol, Protocol,
):
    """Read-only request preparation and traversal settings for resume audit."""

    @property
    def processing(self) -> ContentRulesProtocol: ...
    @property
    def cache_manager(self) -> CacheManagerProtocol: ...


@runtime_checkable
class ProcessorConfigProtocol(Protocol):
    """
    Everything RecursiveProcessor, the l10n helpers and the API call read.

    The processor passes this object on to call_model_api() and
    unmask_tags(), so their needs (metrics, max_error_display) are part of it.
    """

    @property
    def logger(self) -> Logger: ...
    @property
    def is_debug_mode(self) -> bool: ...
    @property
    def log_level(self) -> str: ...
    @property
    def cache_enabled(self) -> bool: ...
    @property
    def cache_manager(self) -> CacheManagerProtocol: ...
    @property
    def cache_auto_save_interval(self) -> int: ...
    @property
    def resume_save_interval(self) -> int: ...
    @property
    def file_ops(self) -> FileOperationsProtocol: ...
    @property
    def glossary_patterns_cache(self) -> GlossaryPatternCacheProtocol: ...
    @property
    def value_deduplication_enabled(self) -> bool: ...
    @property
    def metrics(self) -> MetricsProtocol: ...
    @property
    def leaf_outcomes(self) -> LeafOutcomeRecorderProtocol: ...
    @property
    def usage_ledger(self) -> UsageLedgerProtocol: ...
    @property
    def circuit_breaker(self) -> CircuitBreakerProtocol: ...
    @property
    def validation(self) -> ValidationConfigProtocol: ...
    @property
    def processing(self) -> ContentRulesProtocol: ...
    @property
    def log_dir(self) -> str: ...
    @property
    def max_recursion_depth(self) -> int: ...
    @property
    def dedup_log_interval(self) -> int: ...
    @property
    def max_error_display(self) -> int: ...

    def print_glossary_cache_stats(self) -> None: ...

# ============================================================================
# RUNTIME CONFIGURATION PROTOCOL
# ============================================================================
@runtime_checkable
class RuntimeConfigFactoryProtocol(Protocol):
    """Builds the flat runtime dictionaries passed to the API call."""

    @property
    def processing(self) -> ContentRulesProtocol: ...

    def get_stage_config(self, operation: str) -> dict: ...


class MigrationConfigProtocol(ResumeAuditConfigProtocol, RuntimeConfigFactoryProtocol, Protocol):
    """Request preparation and stage settings supplied by the composition root."""

# ============================================================================
# RUN-LEVEL SETTINGS PROTOCOLS
# ============================================================================
@runtime_checkable
class PreflightProtocol(Protocol):
    """Endpoint check performed before a run ([preflight] of llm.toml)."""

    @property
    def check_availability(self) -> bool: ...
    @property
    def timeout(self) -> int: ...

@runtime_checkable
class ResilienceProtocol(Protocol):
    """Failure thresholds of a run ([resilience] of conductor.toml)."""

    @property
    def max_consecutive_failures(self) -> int: ...
    @property
    def max_failure_ratio(self) -> float: ...
    @property
    def fail_on_any_error(self) -> bool: ...


class HttpAttemptSnapshot(NamedTuple):
    """One coherent view of admission and stop state for an HTTP attempt."""

    started: bool
    stop_requested: bool
    abandon: bool
    forced: bool
    signal_name: str

class HttpAttemptControlProtocol(Protocol):
    """Admission and observation needed by one HTTP wait."""

    def try_start(self) -> bool: ...

    def snapshot(self) -> HttpAttemptSnapshot: ...

    def finish_wait(self) -> None: ...

    def publish_stop(self, wait: str) -> None: ...

class FileStopProgress(NamedTuple):
    """File, stage, and finished-leaf count for one stop line."""

    relative_path: str
    stage: str
    leaves_done: int


@runtime_checkable
class HeartbeatProgressProtocol(Protocol):
    """
    Leaf/stage progress ticks for the run heartbeat.

    Owned by the CLI writer; RecursiveProcessor only calls these methods
    and never learns about the target or the exit code.
    """

    def begin_stage(self, stage: str, leaves_total: int) -> None: ...
    def note_leaf(self) -> None: ...
    def set_activity(self, activity: str) -> None: ...
    def leaf_progress(self) -> Optional[FileStopProgress]: ...
    def mark_file_stop_logged(self) -> None: ...

# ============================================================================
# ROOT CONFIGURATION PROTOCOL
# ============================================================================
@runtime_checkable
class ConfigProtocol(ProcessorConfigProtocol, CacheConfigProtocol, Protocol):
    """
    Root protocol of the configuration facade.

    Meant ONLY for the entry point and llm_conductor/cli; internal components depend
    on the narrow protocols above.
    """

    @property
    def profile_name(self) -> str: ...
    @property
    def heartbeat_interval_sec(self) -> int: ...
    @property
    def translation_api(self) -> APIConfigProtocol: ...
    @property
    def verification_api(self) -> APIConfigProtocol: ...
    @property
    def preflight(self) -> PreflightProtocol: ...
    @property
    def resilience(self) -> ResilienceProtocol: ...

    @property
    def processing(self) -> ContentRulesProtocol: ...

    def get_stage_config(self, operation: str) -> dict: ...
    def print_api_metrics(self) -> None: ...
    def print_stage_usage_summary(self) -> None: ...
    def print_token_metrics(self) -> None: ...
    def print_leaf_outcome_banner(self) -> None: ...
    def failure_ratio_violations(self) -> List[Tuple[str, float]]: ...


class PromptReadinessProtocol(Protocol):
    """Validate authored prompt grammar for one selected native stage."""

    def __call__(self, stage: str, system: str, user: str) -> Tuple[str, ...]: ...


class NativeRequestEndpointProtocol(Protocol):
    """Provider settings needed for native payload preparation."""

    @property
    def protocol(self) -> str: ...
    @property
    def model(self) -> str: ...
    @property
    def endpoint(self) -> str: ...


class LeafTransportProtocol(HasLogger, HasDebugMode, Protocol):
    """Per-run transport counters and resilience controls."""

    @property
    def metrics(self) -> MetricsProtocol: ...
    @property
    def usage_ledger(self) -> UsageLedgerProtocol: ...
    @property
    def circuit_breaker(self) -> CircuitBreakerProtocol: ...


class NativeTransportEndpointProtocol(NativeRequestEndpointProtocol, Protocol):
    """Only the connection settings required to send a prepared request."""

    @property
    def api_key(self) -> str | None: ...
    @property
    def timeout_seconds(self) -> int: ...
    @property
    def max_attempts(self) -> int: ...
    @property
    def retry_backoff_base(self) -> float: ...

    def require_credentials(self, stage: str) -> None: ...


class NativeRequestStageProtocol(Protocol):
    """One native stage's effective generation settings."""

    @property
    def name(self) -> str: ...
    @property
    def api(self) -> NativeRequestEndpointProtocol: ...
    @property
    def system(self) -> str: ...
    @property
    def user(self) -> str: ...

    def transport_sampling(self) -> Dict[str, Any]: ...


class NativeRequestKeyProtocol(Protocol):
    """Supply the full native identity of an actual, nonpreliminary request."""

    def __call__(self, request: 'NativeLeafRequest') -> str: ...


class TomlReaderProtocol(Protocol):
    """Read a TOML document through the configured file operations."""

    def read_document(self, path: str, description: str, *, allow_utf8_bom: bool = False) -> Dict[str, Any]: ...
    def parse_document(self, path: str, text: str, *, allow_utf8_bom: bool = False) -> Dict[str, Any]: ...


class NativeReadServicesFactoryProtocol(Protocol):
    """Create read-only command services using effective conductor settings."""

    def __call__(self, timeout: int, threshold_mib: int, log_level: str
                 ) -> Tuple[TomlReaderProtocol, FileOperationsProtocol, Logger]: ...


class TemplateWriterProtocol(Protocol):
    """Exclusive creation operations needed by native init."""

    def create_directory(self, path: str) -> None: ...
    def create_text_if_absent(self, file_path: str, data: str) -> bool: ...
