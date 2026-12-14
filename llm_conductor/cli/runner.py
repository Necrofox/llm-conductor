# -*- coding: utf-8 -*-
"""
The run command: every file of a target through the selected stages.

FilePipeline processes one file; TargetRunner locks the target and the
cache, checks the endpoints, walks the files - a failed file does not stop
the others - and turns everything that went wrong into one exit code.
"""
import json
import os
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from enum import Enum
from functools import partial
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)

from llm_conductor.cli.cache_reconcile import reconcile_caches
from llm_conductor.cli.context_file import ContextSource
from llm_conductor.cli.exit_status import ExitStatus
from llm_conductor.cli.glossary import GlossaryResolver, GlossarySource
from llm_conductor.cli.heartbeat import HeartbeatWriter
from llm_conductor.cli.preflight import validate_target_inputs
from llm_conductor.cli.resume_audit import AuditJob, ResumeAuditor
from llm_conductor.cli.run_options import RunOptions
from llm_conductor.cli.targets import ResultLayout, RunTarget, TargetEntry
from llm_conductor.cli.validators import (
    check_api_availability,
    validate_input_data,
    validate_runtime_config,
)
from llm_conductor.cli.verification_input import (
    VerificationInputReader,
    verification_provenance,
)
from llm_conductor.cli.work_inputs import WorkInputs
from llm_conductor.constants import (
    CACHE_LOCK_FILENAME,
    EXIT_API_UNAVAILABLE,
    EXIT_CONFIG_ERROR,
    EXIT_CONSECUTIVE_FAILURES,
    EXIT_FAILURE_RATIO_EXCEEDED,
    EXIT_INTERNAL_ERROR,
    EXIT_INTERRUPTED,
    EXIT_SUCCESS,
    EXIT_TARGET_LOCKED,
    EXIT_USAGE_ERROR,
    HEARTBEAT_ACTIVITY_PROCESSING,
    HEARTBEAT_ACTIVITY_WAITING_API,
    HEARTBEAT_STATUS_COMPLETED,
    HEARTBEAT_STATUS_INTERRUPTED,
    INPUT_UNKNOWN,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    PROGRESS_DB_FILENAME,
    RUN_REPORT_FILENAME,
    STAGE_FINAL,
    STAGE_REDACTED,
    STAGE_TRANSLATED,
    USAGE_REPORT_FILENAME,
)
from llm_conductor.core.api_client import translate_key, verify_key
from llm_conductor.core.cache import format_sampling_omission
from llm_conductor.core.io import safe_write_file
from llm_conductor.core.locking import FileLock
from llm_conductor.core.migration_guard import require_no_migration
from llm_conductor.core.progress import ProgressStore, open_resume_audit_source
from llm_conductor.core.progress_types import ResumeAuditStage, WorkLeaf
from llm_conductor.core.review import (
    CachePopulation,
    cache_population,
    operation_for_stage,
)
from llm_conductor.core.shutdown import (
    begin_finalization,
    current_signal_name,
    is_forced_stop,
    is_shutdown_requested,
    publish_observed_stop,
    raise_if_stop_requested,
    set_stop_observer,
)
from llm_conductor.exceptions import (
    ConfigValidationError,
    FileOperationError,
    LockUnavailableError,
    ProgressError,
    ReviewError,
    RunInterrupted,
)
from llm_conductor.interfaces import (
    APIConfigProtocol,
    ConfigProtocol,
    HeartbeatProgressProtocol,
    ProgressStorageProtocol,
    ResumeAuditSourceProtocol,
    RuntimeConfigFactoryProtocol,
)
from llm_conductor.l10n.preview import PreviewSelection
from llm_conductor.l10n.processor import process_stage_recursive
from llm_conductor.l10n.tag_nesting import TagNestingRules


def _fingerprint_metadata(raw: Optional[str]) -> Dict[str, str]:
    """Stored component fingerprints, or an empty map when they are absent."""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(key): str(value) for key, value in parsed.items()}


@dataclass(frozen=True)
class ProfileEndpoints:
    """Translation and verification endpoints for one llm.toml profile."""

    translation: APIConfigProtocol
    verification: APIConfigProtocol


class FileStatus(Enum):
    """How the processing of one file ended."""

    DONE = 'done'          # every selected stage ran; the final result is written
    FAILED = 'failed'      # unreadable input, invalid data or an unwritable result
    ABORTED = 'aborted'    # a stage was stopped by the circuit breaker; a partial final result is written
    CRASHED = 'crashed'    # an unexpected internal error


class FileOutcome(NamedTuple):
    """Result of processing one file."""

    entry: TargetEntry
    status: FileStatus
    tripped_operation: Optional[str] = None


StageFunction = Callable[..., Any]


class FilePipeline:
    """
    Runs the selected stages over one file and writes its results.

    Stateless between files: every call of process() works on its own data,
    the shared state (caches, metrics, circuit breaker) lives in the Config.
    """

    def __init__(self, config: ConfigProtocol, layout: ResultLayout,
                 heartbeat: Optional[HeartbeatProgressProtocol] = None,
                 *,
                 preview_prompts: bool = False,
                 preview_only: bool = False,
                 preview: Optional[PreviewSelection] = None,
                 continue_stage: bool = False,
                 progress: Optional[ProgressStorageProtocol] = None,
                 preview_progress: Optional[ResumeAuditSourceProtocol] = None,
                 canonical_imports: Optional[Mapping[str, str]] = None):
        """
        Args:
            config: Configuration of the run (logger, caches, resilience).
            layout: Where results are written.
            heartbeat: Optional progress ticks for process_stage_recursive.
            preview_prompts: Print the effective user prompt of each shown leaf.
            preview_only: Print prompts and skip the model, the cache and result writes.
            preview: Shared path filter, limit, and JSONL sink. Emission only.
            continue_stage: Reuse matching leaves from the progress database.
            progress: Open progress store. None when the stage must not touch it.
            preview_progress: Read-only snapshot for an audited verification preview.
            canonical_imports: Imported answers for this work, keyed by full cache key.
        """
        self._config = config
        self._layout = layout
        self._inputs = VerificationInputReader(config, layout)
        self._heartbeat = heartbeat
        self._preview_prompts = preview_prompts
        self._preview_only = preview_only
        self._preview = preview
        self._continue_stage = continue_stage
        self._progress = progress
        self._preview_progress = preview_progress
        self._canonical_imports = canonical_imports or {}

    def _write_final(self, entry: TargetEntry, data: Any) -> str:
        """
        Write the final result of a file.

        Returns:
            Its path.

        Raises:
            FileOperationError: If it cannot be written.
        """
        path = self._layout.prepare(STAGE_FINAL, entry)
        if not safe_write_file(path, data, "final output", self._config.file_ops, self._config.logger):
            raise FileOperationError(f"failed to write {path}")
        if self._progress is not None:
            self._progress.mark_published(entry.relative_path, STAGE_FINAL)
        return path

    def _run_stage(self, entry: TargetEntry, stage: str, data: Any, source: Any,
                   process_func: StageFunction, operation_type: str,
                   glossary: Dict[str, str],
                   runtime_configs: Dict[str, dict],
                   context_rules: Tuple = (),
                   *,
                   verification_preliminary: bool = False) -> Any:
        """Run one stage over the tree and write its stage result."""
        output_path = "" if self._preview_only else self._layout.prepare(stage, entry)
        input_kind = INPUT_UNKNOWN
        input_kinds: Mapping[str, str] = {}
        if operation_type == OPERATION_VERIFICATION:
            accepted = self._progress.fetch_leaves(entry.relative_path, STAGE_TRANSLATED) if self._progress else {}
            input_kind, input_kinds = verification_provenance(entry, accepted)
        return process_stage_recursive(
            output_path,
            stage,
            data,
            source,  # the source: glossary terms are matched against it
            process_func,
            operation_type == OPERATION_VERIFICATION,
            self._config,
            glossary,
            operation_type,
            runtime_config=dict(runtime_configs[operation_type]),
            context_rules=context_rules,
            preview_prompts=self._preview_prompts,
            preview_only=self._preview_only,
            preview=self._preview,
            verification_preliminary=verification_preliminary,
            heartbeat=self._heartbeat,
            continue_stage=self._continue_stage,
            progress=None if self._preview_only else self._progress,
            relative_path=entry.relative_path,
            canonical_imports=None if self._preview_only else self._canonical_imports,
            on_shutdown_checkpoint=partial(self._write_leaves_sidecar, entry),
            input_kind=input_kind,
            input_kinds=input_kinds,
        )

    def _write_leaves_sidecar(self, entry: TargetEntry) -> None:
        """Persist per-leaf stage statuses for this file under result/leaves/."""
        path = self._layout.prepare_leaves(entry)
        payload = self._config.leaf_outcomes.file_sidecar_dict(entry.relative_path)
        if not safe_write_file(
            path, payload, f"leaf status for {entry.relative_path}",
            self._config.file_ops, self._config.logger,
        ):
            self._config.logger.warning(f"Failed to write leaf status sidecar {path}")

    def _abort(self, entry: TargetEntry, data: Any, operation_type: str) -> FileOutcome:
        """Write the partial final result of a stage stopped by the circuit breaker."""
        self._config.logger.error(
            f"{operation_type} stage aborted by the circuit breaker "
            f"([resilience].max_consecutive_failures); writing partial results."
        )
        final_path = self._write_final(entry, data)
        self._config.logger.info(f"Final output (partial) saved to {final_path}")
        return FileOutcome(entry, FileStatus.ABORTED, operation_type)

    def _stop_before_stage(self, entry: TargetEntry, stage_label: str) -> None:
        """Do not enter another stage after a stop has been requested.

        A stage that already finished is not described as force-stopped.
        """
        if not is_shutdown_requested():
            return
        self._config.logger.warning(
            f"Stop accepted; not starting {stage_label} for {entry.relative_path}."
        )
        raise_if_stop_requested()

    def _process(self, entry: TargetEntry, options: RunOptions,
                 glossary: Dict[str, str],
                 runtime_configs: Dict[str, dict],
                 context_rules: Tuple = ()) -> FileOutcome:
        """
        The stages of one file.

        Raises:
            FileOperationError: If an input cannot be read or a result cannot be written.
            OSError: If a result directory cannot be created.
        """
        source = self._inputs.original(entry)
        if not validate_input_data(source, entry.source_path, self._config):
            raise FileOperationError(f"invalid input data in {entry.source_path}")

        self._config.leaf_outcomes.set_active_file(entry.relative_path)

        data = source
        if options.translates:
            self._stop_before_stage(entry, 'translation')
            data = self._run_stage(
                entry, STAGE_TRANSLATED, data, source, translate_key,
                OPERATION_TRANSLATION, glossary, runtime_configs, context_rules)
            if not self._preview_only:
                self._write_leaves_sidecar(entry)
            if self._config.circuit_breaker.is_tripped(OPERATION_TRANSLATION):
                return self._abort(entry, data, OPERATION_TRANSLATION)

        if options.verifies:
            self._stop_before_stage(entry, 'verification')
            if not options.translates:
                saved = None
                if self._continue_stage and self._progress is not None:
                    saved = ResumeAuditStage(
                        self._progress.fetch_file_stage(entry.relative_path, STAGE_TRANSLATED),
                        self._progress.fetch_leaves(entry.relative_path, STAGE_TRANSLATED),
                    )
                elif self._preview_progress is not None:
                    saved = self._preview_progress.fetch(entry.relative_path, STAGE_TRANSLATED)
                rules = runtime_configs[OPERATION_VERIFICATION].get('processing', self._config.processing)
                data = self._inputs.verification_input(
                    entry, source, saved, rules=rules, translated_stale=bool(self._progress and
                    self._progress.is_view_stale(entry.relative_path, STAGE_TRANSLATED)))
                if entry.draft_path is not None:
                    self._config.logger.info(f"Loaded draft data from {entry.draft_path}")
                else:
                    translated_path = self._layout.stage_path(STAGE_TRANSLATED, entry)
                    self._config.logger.info(
                        f"Loaded translated data from {translated_path}"
                    )
            data = self._run_stage(
                entry, STAGE_REDACTED, data, source, verify_key,
                OPERATION_VERIFICATION, glossary, runtime_configs, context_rules,
                verification_preliminary=self._preview_only and options.translates)
            if not self._preview_only and (
                options.translates or self._config.leaf_outcomes.sidecar_was_merged()
            ):
                self._write_leaves_sidecar(entry)
            if self._config.circuit_breaker.is_tripped(OPERATION_VERIFICATION):
                return self._abort(entry, data, OPERATION_VERIFICATION)

        if self._preview_only:
            return FileOutcome(entry, FileStatus.DONE)

        final_path = self._write_final(entry, data)
        self._config.logger.info(f"Final output saved to {final_path}")
        return FileOutcome(entry, FileStatus.DONE)

    def process(self, entry: TargetEntry, options: RunOptions,
                glossary: Dict[str, str],
                runtime_configs: Dict[str, dict],
                context_rules: Tuple = ()) -> FileOutcome:
        """
        Process one file; never raises for a problem of this file alone.

        Args:
            entry: The input file (and optional draft).
            options: Stage selection for this file.
            glossary: Glossary {term: translation}.
            runtime_configs: Validated runtime_config per operation type that runs.

        Returns:
            The outcome; FAILED and CRASHED are already logged.
        """
        logger = self._config.logger
        try:
            return self._process(entry, options, glossary, runtime_configs, context_rules)
        except ProgressError:
            raise
        except (FileOperationError, OSError) as e:
            logger.error(f"{entry.relative_path}: {e}")
            return FileOutcome(entry, FileStatus.FAILED)
        except Exception as e:  # noqa: BLE001 - one broken file must not stop the others
            logger.error(f"{entry.relative_path}: unexpected {type(e).__name__}: {e}", include_traceback=True)
            return FileOutcome(entry, FileStatus.CRASHED)


class TargetRunner:
    """
    Executes the run command for a resolved target.

    Holds exclusive OS-level locks on the target file, on the cache
    directory (when used) and on the shared result root (when results go
    under result/<target name>/) for the whole run, so a second run of the
    same target, cache or result root exits with EXIT_TARGET_LOCKED instead
    of interleaving writes. The shared result root is also claimed by an
    owner marker so a different same-named target cannot reuse it.

    Writes ``{cache_dir}/progress_state.json`` for the whole run (even when
    the disk cache is off). On ``RunInterrupted`` the heartbeat is finalized
    with status ``interrupted`` / exit 130, then the exception is re-raised
    so the entry point can exit; locks unwind on the way out.
    """

    def __init__(self, config: ConfigProtocol, target: RunTarget,
                 layout: ResultLayout,
                 factories: Mapping[str, RuntimeConfigFactoryProtocol],
                 endpoints: Mapping[str, ProfileEndpoints],
                 glossaries: Dict[Optional[str], GlossarySource],
                 contexts: Optional[Dict[Optional[str], ContextSource]] = None,
                 default_options: Optional[RunOptions] = None,
                 *,
                 preview_prompts: bool = False,
                 preview_only: bool = False,
                 preview: Optional[PreviewSelection] = None,
                 continue_stage: bool = False):
        """
        Args:
            config: Bootstrap configuration (logger, caches, resilience).
            target: The resolved target.
            layout: Where results are written.
            factories: Runtime config factories keyed by absolute llm.toml path.
            endpoints: API endpoints keyed by the same llm.toml paths.
            glossaries: Glossary sources keyed by absolute path (``None`` → empty).
            default_options: Fallback stage when an entry has no overrides
                (lone JSON path); unused when every entry carries its own settings.
            continue_stage: Reuse matching leaves from the progress database.
        """
        self._config = config
        self._target = target
        self._layout = layout
        self._factories = factories
        self._endpoints = endpoints
        self._glossaries = glossaries
        self._contexts = contexts or {}
        self._default_options = default_options or RunOptions()
        self._preview_prompts = preview_prompts
        self._preview_only = preview_only
        self._preview = preview
        self._continue_stage = continue_stage
        self._canonical_imports: Mapping[str, str] = {}
        self._sampling_omission_logged: set[Tuple[str, str]] = set()
        self._progress_kept = False
        self._partial_file_outcomes: List[FileOutcome] = []
        self._caches_loaded = False
        self._progress_for_cache: Optional[ProgressStore] = None
        self._finalization_started = False
        self._forced_interruption = False
        self._report_ready = False
        self._outcomes: List[FileOutcome] = []
        self._heartbeat: Optional[HeartbeatWriter] = None

    def _record_problem(self, status: ExitStatus, code: int, reason: str) -> None:
        """Record a run error before requesting its heartbeat publication."""
        status.record(code, reason)
        if self._heartbeat is not None and not is_forced_stop():
            self._heartbeat.set_problems(status.records)

    def _write_preview(self) -> bool:
        """Write the preview JSONL when one was requested."""
        if self._preview is None:
            return True
        return self._preview.write(self._config.file_ops, self._config.logger)

    def _options_for(self, entry: TargetEntry) -> RunOptions:
        """Effective stage for one entry."""
        if self._target.is_manifest:
            return RunOptions.for_entry(entry)
        return self._default_options

    def _profile_path_for(self, entry: TargetEntry) -> str:
        """Absolute llm.toml path for one entry."""
        if entry.llm_config_path is not None:
            return entry.llm_config_path
        # Bootstrap profile: the only key when a lone JSON uses CLI --llm-config.
        return next(iter(self._factories))

    def _glossary_for(self, entry: TargetEntry) -> GlossarySource:
        """Glossary source for one entry."""
        return self._glossaries.get(entry.glossary_path, GlossarySource())

    def _context_for(self, entry: TargetEntry) -> ContextSource:
        """Context catalog for one entry."""
        if entry.context_path is not None and entry.context_path in self._contexts:
            return self._contexts[entry.context_path]
        return self._contexts.get(None, ContextSource())

    def _union_operations(self) -> Tuple[str, ...]:
        """Union of operation types across all entries, in pipeline order."""
        need_translate = False
        need_verify = False
        for entry in self._target.entries:
            options = self._options_for(entry)
            need_translate = need_translate or options.translates
            need_verify = need_verify or options.verifies
        selected = []
        if need_translate:
            selected.append(OPERATION_TRANSLATION)
        if need_verify:
            selected.append(OPERATION_VERIFICATION)
        return tuple(selected)

    def _log_parameters(self) -> None:
        """Log what the run is about to do."""
        logger = self._config.logger
        kind = f"manifest, {len(self._target.entries)} file(s)" if self._target.is_manifest else "file"
        logger.info(f"  - Target: {self._target.path} ({kind})")
        if self._target.is_manifest:
            logger.info("  - Stages: per-target (see each file)")
        else:
            options = self._options_for(self._target.entries[0]) if self._target.entries else self._default_options
            logger.info(f"  - Stages: {', '.join(options.operations)}")
        logger.info(f"  - Results: {self._layout.root}")
        cache = self._config.cache_dir if self._config.cache_enabled else "disabled"
        logger.info(f"  - Cache: {cache}")
        if self._continue_stage:
            logger.info("  - Stage resume: --continue (reuse matching accepted leaves)")
        if self._target.is_manifest:
            logger.info("  - Glossary: per-target")
            logger.info("  - Context: per-target")
        else:
            entry = self._target.entries[0] if self._target.entries else None
            glossary = self._glossary_for(entry) if entry else GlossarySource()
            context = self._context_for(entry) if entry else ContextSource()
            logger.info(f"  - {glossary.describe()}")
            logger.info(f"  - {context.describe()}")
        logger.info(f"  - Log level: {self._config.log_level}")

    def _acquire_locks(self, locks: ExitStack) -> None:
        """
        Lock the target, enabled cache, and result root for the whole run.

        Raises:
            LockUnavailableError: If a lock is held by another command.
        """
        locks.enter_context(FileLock(self._target.path))
        root_lock = os.path.join(self._layout.root, CACHE_LOCK_FILENAME)
        locks.enter_context(FileLock(root_lock, create=True))
        if self._config.cache_enabled:
            cache_lock = os.path.join(self._config.cache_dir, CACHE_LOCK_FILENAME)
            if os.path.normcase(os.path.realpath(cache_lock)) != os.path.normcase(os.path.realpath(root_lock)):
                locks.enter_context(FileLock(cache_lock, create=True))

    def _runtime_configs_for(self, entry: TargetEntry, options: RunOptions) -> Dict[str, dict]:
        """
        Validated runtime configurations of the stages that run for one entry.

        Raises:
            ConfigValidationError: If one is invalid.
        """
        factory = self._factories[self._profile_path_for(entry)]
        configs: Dict[str, dict] = {}
        if options.translates:
            translation = factory.get_stage_config(OPERATION_TRANSLATION)
            configs[OPERATION_TRANSLATION] = validate_runtime_config(
                translation, self._config, OPERATION_TRANSLATION)
        if options.verifies:
            verification = factory.get_stage_config(OPERATION_VERIFICATION)
            configs[OPERATION_VERIFICATION] = validate_runtime_config(
                verification, self._config, OPERATION_VERIFICATION)
        profile = self._profile_path_for(entry)
        for operation_type, runtime in configs.items():
            notice = format_sampling_omission(runtime)
            logged = (profile, operation_type)
            if notice is not None and logged not in self._sampling_omission_logged:
                self._sampling_omission_logged.add(logged)
                self._config.logger.info(f"{operation_type}: {notice}")
        return configs

    def _endpoints_available(self) -> bool:
        """
        Preflight check of every endpoint required by any entry.

        Skipped when [preflight].check_availability is false.

        Returns:
            False if an endpoint failed the check (the reason is logged).
        """
        config = self._config
        if not config.preflight.check_availability:
            config.logger.info("API availability check disabled ([preflight].check_availability = false)")
            return True

        checked: set[Tuple[str, str, str, str, bool]] = set()
        for entry in self._target.entries:
            options = self._options_for(entry)
            runtime_configs = self._runtime_configs_for(entry, options)
            ends = self._endpoints[self._profile_path_for(entry)]
            pairs = []
            if options.translates:
                pairs.append((OPERATION_TRANSLATION, ends.translation))
            if options.verifies:
                pairs.append((OPERATION_VERIFICATION, ends.verification))
            for operation_type, api in pairs:
                omitted = runtime_configs[operation_type]['omit_parameters']
                probe_identity = (
                    api.url, api.model, api.api_type, api.max_tokens_param,
                    'num_predict' in omitted,
                )
                if probe_identity in checked:
                    continue
                if is_shutdown_requested():
                    raise_if_stop_requested()
                config.logger.info(f"Checking {operation_type} API availability "
                                   f"({os.path.basename(self._profile_path_for(entry))})...")
                available = check_api_availability(api.url, api.model, api.api_type, config,
                                              api_key=api.api_key, timeout=config.preflight.timeout,
                                              max_tokens_param=api.max_tokens_param,
                                              omit_parameters=omitted)
                raise_if_stop_requested()
                if not available:
                    config.logger.error(f"{operation_type.capitalize()} API is not available. "
                                        f"Check the profile and the API server.")
                    return False
                checked.add(probe_identity)
                if is_shutdown_requested():
                    raise_if_stop_requested()
        return True

    def _save_caches(self) -> None:
        """Write loaded reply caches once leaf locks have unwound.

        Skipped until both caches have been loaded, so an early stop cannot
        replace an existing cache file with an empty snapshot.
        """
        if not self._caches_loaded:
            return
        try:
            operations = (
                (OPERATION_TRANSLATION, OPERATION_VERIFICATION)
                if is_shutdown_requested() else self._union_operations()
            )
            saved = [self._config.cache_manager.save(operation) for operation in operations]
            if all(saved):
                self._config.logger.info("Cache saved.")
            else:
                self._config.logger.warning(
                    "Some caches could not be saved; accepted progress was kept. "
                    "The next --continue will retry cache population."
                )
        except Exception as exc:  # noqa: BLE001 - stop must still exit 130
            self._config.logger.warning(f"Failed to save caches during finalization: {exc}")

    def _write_run_artifacts(self) -> None:
        """Write run_report.json and usage.json under the result root."""
        root = self._layout.root
        try:
            os.makedirs(root, exist_ok=True)
        except OSError as exc:
            self._config.logger.warning(f"Cannot create result root for reports: {exc}")
            return

        report_path = os.path.join(root, RUN_REPORT_FILENAME)
        usage_path = os.path.join(root, USAGE_REPORT_FILENAME)
        file_ops = self._config.file_ops
        logger = self._config.logger

        if safe_write_file(
            report_path, self._config.leaf_outcomes.build_run_report(),
            "run report", file_ops, logger,
        ):
            logger.info(f"Run report written to {report_path}")
        else:
            logger.warning(f"Failed to write run report {report_path}")

        if safe_write_file(
            usage_path, self._config.usage_ledger.build_export(),
            "usage report", file_ops, logger,
        ):
            logger.info(f"Usage report written to {usage_path}")
        else:
            logger.warning(f"Failed to write usage report {usage_path}")

    def _warn_residual_cache_miss_ratio(self, operation_type: str, ratio: float) -> None:
        """
        Explain exit 5 when this run only re-queried cache misses.

        Rejected replies are never cached, so a second run with a warm cache
        may call the model only for those residual leaves. Failure ratio is
        then measured against that smaller request set — a prior successful
        run can still exit 5 if those leaves fail again. Cache hits > 0 is
        the signal that this stage was a partial rerun, not a cold start.
        """
        cache_stats = self._config.cache_manager.get_stats(operation_type)
        if cache_stats.get('hits', 0) <= 0:
            return

        total = (self._config.metrics.get_snapshot()
                 .get(operation_type, {})
                 .get('total_requests', 0))
        self._config.logger.warning(
            f"{operation_type}: {total} model request(s) were cache misses "
            f"(new values or prior validation rejects - rejects are never cached). "
            f"Failure ratio {ratio:.1%} is measured against this run's requests only; "
            f"a prior successful run can still exit with code {EXIT_FAILURE_RATIO_EXCEEDED} "
            f"on a cache rerun if those residual leaves fail again. "
            f"Fix the prompt/model, or remeasure with --no-cache."
        )

    def _report(self, outcomes: List[FileOutcome], status: ExitStatus) -> None:
        """Print the run metrics and record failure shares above [resilience].max_failure_ratio."""
        config = self._config
        config.print_api_metrics()
        config.print_stage_usage_summary()
        if any(g.terms for g in self._glossaries.values()):
            config.print_glossary_cache_stats()
        config.print_token_metrics()
        config.print_leaf_outcome_banner()

        threshold = config.resilience.max_failure_ratio
        for operation_type, ratio in config.failure_ratio_violations():
            message = (f"{operation_type}: failure ratio {ratio:.1%} exceeds the "
                       f"[resilience].max_failure_ratio threshold of {threshold:.1%}")
            config.logger.error(message)
            self._record_problem(status, EXIT_FAILURE_RATIO_EXCEEDED, message)
            self._warn_residual_cache_miss_ratio(operation_type, ratio)

        failed = [o.entry.relative_path for o in outcomes if o.status is FileStatus.FAILED]
        if failed:
            ratio = len(failed) / len(outcomes)
            config.logger.error(f"{len(failed)} of {len(outcomes)} file(s) failed: {', '.join(failed)}")
            if ratio > threshold:
                message = (f"file failure ratio {ratio:.1%} exceeds the "
                           f"[resilience].max_failure_ratio threshold of {threshold:.1%}")
                config.logger.error(message)
                self._record_problem(status, EXIT_FAILURE_RATIO_EXCEEDED, message)

        if config.resilience.fail_on_any_error and config.leaf_outcomes.has_untreated_error():
            message = (
                "one or more leaves ended degraded "
                "([resilience].fail_on_any_error is enabled)"
            )
            config.logger.error(message)
            self._record_problem(status, EXIT_FAILURE_RATIO_EXCEEDED, message)

    def _process_file_entries(self, status: ExitStatus, heartbeat: HeartbeatWriter,
                              pipeline: FilePipeline, entries: Sequence,
                              outcomes: List[FileOutcome]) -> List[FileOutcome]:
        """Walk entries until the circuit breaker stops the rest."""
        for index, entry in enumerate(entries, 1):
            if is_shutdown_requested():
                self._config.logger.warning(
                    f"Stop accepted; not starting {entry.relative_path}."
                )
                raise_if_stop_requested()
            options = self._options_for(entry)
            glossary = self._glossary_for(entry)
            context = self._context_for(entry)
            runtime_configs = self._runtime_configs_for(entry, options)

            if self._target.is_manifest:
                self._config.logger.info("=" * 70)
                self._config.logger.info(f"File {index}/{len(entries)}: {entry.relative_path}")
                self._config.logger.info(
                    f"  stage={options.stage} "
                    f"llm_config={entry.llm_config_path or '(bootstrap)'} "
                    f"glossary={glossary.path or '(none)'} "
                    f"context={context.path or '(none)'}"
                    + (f" draft={entry.draft_path}" if entry.draft_path else "")
                )
                self._config.logger.info("=" * 70)

            heartbeat.on_file_start(entry, index)
            outcome = pipeline.process(
                entry, options, glossary.terms, runtime_configs, context.rules,
            )
            outcomes.append(outcome)
            heartbeat.on_file_done(entry.relative_path, outcome.status.value)

            if outcome.status is FileStatus.CRASHED:
                self._record_problem(status, EXIT_INTERNAL_ERROR, f"internal error while processing {entry.relative_path}")
            if outcome.status is FileStatus.ABORTED:
                self._record_problem(status, EXIT_CONSECUTIVE_FAILURES,
                              f"{outcome.tripped_operation} stopped by the circuit breaker")
                skipped = len(entries) - index
                if skipped:
                    self._config.logger.error(f"Circuit breaker: {skipped} remaining file(s) not processed.")
                break

        return outcomes

    def _process_files(self, status: ExitStatus,
                       heartbeat: HeartbeatWriter,
                       progress: ProgressStorageProtocol) -> List[FileOutcome]:
        """
        Process the files in order; the circuit breaker stops the rest.

        Returns:
            The outcomes of the processed files.
        """
        pipeline = FilePipeline(
            self._config, self._layout, heartbeat=heartbeat,
            preview_prompts=self._preview_prompts,
            preview_only=self._preview_only,
            preview=self._preview,
            continue_stage=self._continue_stage,
            progress=progress,
            canonical_imports=self._canonical_imports,
        )
        entries = self._target.entries
        outcomes: List[FileOutcome] = []

        try:
            return self._process_file_entries(
                status, heartbeat, pipeline, entries, outcomes,
            )
        except ProgressError:
            self._partial_file_outcomes = list(outcomes)
            raise

    def _request_text_by_cache_key(self, leaves: Sequence[WorkLeaf]) -> Dict[str, Tuple[str, WorkLeaf]]:
        """Recover compatible unmasked inputs; stale leaves never seed an index."""
        inputs = WorkInputs(self._target, self._layout, leaves,
                            self._config.file_ops, self._config.logger)
        sources: Dict[str, Tuple[str, WorkLeaf]] = {}
        for leaf in leaves:
            if leaf.cache_key in sources:
                continue
            try:
                texts = inputs.resolve(leaf)
            except (ReviewError, FileOperationError) as exc:
                self._config.logger.warning(f"Cannot recover accepted cache input: {exc}")
                continue
            if texts.source is not None:
                sources[leaf.cache_key] = (texts.source, leaf)
        return sources

    def _warm_accepted_cache(
        self, population: CachePopulation, leaves: Sequence[WorkLeaf],
    ) -> None:
        """
        Write resolved accepted answers into the enabled cache before the walk.

        A failed write is logged. Accepted progress is not rolled back, and the
        next ``--continue`` tries again.
        """
        cache_manager = self._config.cache_manager
        tag_nesting = TagNestingRules.from_config(self._config.validation)
        try:
            sources = self._request_text_by_cache_key(leaves)
            for seed in population.seeds:
                if seed.cache_key not in sources:
                    continue
                source, leaf = sources[seed.cache_key]
                if tag_nesting is not None and tag_nesting.problem(source) is None:
                    location = f"{leaf.relative_path} stage {leaf.stage} leaf {leaf.leaf_path}"
                    if not tag_nesting.allows_saved(
                        seed.value, "cache seed", logger=self._config.logger, location=location,
                    ):
                        continue
                fingerprints = _fingerprint_metadata(seed.fingerprints_json)
                metadata = {'fingerprints': fingerprints} if fingerprints else None
                cache_manager.set(
                    operation_for_stage(seed.stage),
                    seed.cache_key,
                    seed.value,
                    metadata,
                    source_value=source,
                )
            for operation_type in (OPERATION_TRANSLATION, OPERATION_VERIFICATION):
                if not cache_manager.save(operation_type):
                    raise FileOperationError(f"Could not save {operation_type} cache")
        except Exception as exc:  # noqa: BLE001 - cache durability must not undo accepted progress
            self._config.logger.warning(
                "Failed to populate the cache from accepted progress; corrections stay "
                f"in the progress database and the next --continue will retry: {exc}"
            )

    def _execute(self, status: ExitStatus, heartbeat: HeartbeatWriter) -> None:
        """
        Everything that happens under the locks.

        Raises:
            ConfigValidationError: If a runtime configuration is invalid.
            TargetError: If ownership or input preflight fails.
        """
        config = self._config
        has_owner = self._layout.check_owner(self._target.path, config.file_ops, config.logger)
        validate_target_inputs(
            self._target, config.file_ops, config.logger,
            layout=self._layout, default_stage=self._default_options.stage,
            content_rules_by_target={
                entry.index: self._factories[self._profile_path_for(entry)].processing
                for entry in self._target.entries
            },
        )
        if not has_owner:
            self._layout.claim_owner(self._target.path, config.file_ops, config.logger)
        heartbeat.start()

        checking = config.preflight.check_availability
        if checking:
            heartbeat.set_activity(HEARTBEAT_ACTIVITY_WAITING_API)
        try:
            available = self._endpoints_available()
        finally:
            if checking:
                heartbeat.set_activity(HEARTBEAT_ACTIVITY_PROCESSING)
        if not available:
            self._record_problem(status, EXIT_API_UNAVAILABLE, "an API endpoint is not available")
            return

        progress = ProgressStore.open(
            self._layout.root, config.file_ops, config.logger,
            continue_mode=self._continue_stage,
        )
        outcomes: List[FileOutcome] = []
        progress_error: Optional[ProgressError] = None
        self._progress_for_cache = progress
        try:
            if config.cache_enabled:
                reconcile_caches(progress, config.file_ops, config.logger,
                                 selected=config.cache_dir,
                                 held_directories=(self._layout.root, config.cache_dir))
            config.cache_manager.bind_review(progress)
            # Cleanup must complete before either cache is loaded or seeded.
            config.cache_manager.load(OPERATION_TRANSLATION)
            config.cache_manager.load(OPERATION_VERIFICATION)
            self._caches_loaded = True
            if self._continue_stage:
                leaves = progress.read_work()
                population = cache_population(leaves)
                self._canonical_imports = population.imports
                if config.cache_enabled:
                    self._warm_accepted_cache(population, leaves)
            try:
                outcomes = self._process_files(status, heartbeat, progress)
                raise_if_stop_requested()
                progress.maybe_vacuum()
                raise_if_stop_requested()
            except ProgressError as exc:
                progress_error = exc
                outcomes = list(self._partial_file_outcomes)
                self._progress_kept = progress.commit_count > 0
        finally:
            if not self._caches_loaded:
                config.cache_manager.bind_review(None)
                progress.close()
                self._progress_for_cache = None

        if progress_error is None or self._progress_kept:
            self._report_ready = True
            self._outcomes = outcomes

        if progress_error is not None:
            raise progress_error

    def preview(self) -> int:
        """Print effective prompts for every selected stage. No locks, API or result writes."""
        config = self._config
        use_progress = self._continue_stage and config.validation.enabled and config.validation.check_tag_nesting
        failed = False
        try:
            snapshot = (
                open_resume_audit_source(self._layout.root, config.file_ops, config.logger)
                if use_progress else nullcontext()
            )
            with snapshot as preview_progress:
                show_stdout = self._preview is None or self._preview.stdout
                pipeline = FilePipeline(
                    config, self._layout, preview_prompts=show_stdout, preview_only=True,
                    preview=self._preview, preview_progress=preview_progress,
                )
                for entry in self._target.entries:
                    options = self._options_for(entry)
                    if options.translates and options.verifies:
                        config.logger.warning(
                            "Offline verification preview uses original text as a placeholder; "
                            "use a translated draft for an exact verification request."
                        )
                    glossary = self._glossary_for(entry)
                    context = self._context_for(entry)
                    runtime_configs = self._runtime_configs_for(entry, options)
                    outcome = pipeline.process(entry, options, glossary.terms, runtime_configs, context.rules)
                    failed = failed or outcome.status != FileStatus.DONE
        except ProgressError as exc:
            config.logger.error(f"{exc}. Nothing was processed.")
            return EXIT_USAGE_ERROR
        if not self._write_preview():
            failed = True
        return EXIT_INTERNAL_ERROR if failed else EXIT_SUCCESS

    def audit_continue(self) -> int:
        """Delegate the prepared file settings to the read-only resume auditor.

        Returns:
            EXIT_SUCCESS for a compatible plan, otherwise EXIT_USAGE_ERROR.
        """
        jobs = []
        for entry in self._target.entries:
            options = self._options_for(entry)
            jobs.append(AuditJob(
                entry=entry, options=options,
                runtime_configs=self._runtime_configs_for(entry, options),
                glossary=self._glossary_for(entry).terms,
                context_rules=self._context_for(entry).rules,
            ))
        return ResumeAuditor(
            self._config, self._layout, jobs,
            partial(open_resume_audit_source, self._layout.root,
                    self._config.file_ops, self._config.logger),
        ).run()

    def _finalize_run(self, status: ExitStatus) -> None:
        """Write terminal artifacts at most once while target locks are held.

        Args:
            status: Accumulator for diagnostic and preview failures.
        """
        if self._finalization_started:
            return
        self._finalization_started = True
        begin_finalization()
        if self._forced_interruption or is_forced_stop():
            return
        try:
            publish_observed_stop()
            if self._report_ready or is_shutdown_requested():
                self._save_caches()
                if self._report_ready and not is_shutdown_requested():
                    self._report(self._outcomes, status)
                self._write_run_artifacts()
            if not self._write_preview():
                self._record_problem(status, EXIT_INTERNAL_ERROR, "failed to write the preview JSONL")
        except Exception as exc:
            if not is_shutdown_requested():
                raise
            self._config.logger.warning(f"Could not finish interrupted run artifacts: {exc}")

    def run(self) -> int:
        """
        Run the pipeline over every file of the target.

        Returns:
            The exit code of the run (EXIT_CODE_PRIORITY decides between problems).
        """
        status = ExitStatus()
        self._log_parameters()
        union_ops = self._union_operations()
        # Heartbeat profile/glossary: bootstrap profile and first non-empty glossary.
        first_glossary = next(
            (g for g in self._glossaries.values() if g.terms),
            GlossarySource(),
        )
        heartbeat = HeartbeatWriter(
            cache_dir=self._config.cache_dir,
            interval_sec=self._config.heartbeat_interval_sec,
            file_ops=self._config.file_ops,
            logger=self._config.logger,
            target=self._target,
            profile_name=self._config.profile_name,
            stages=union_ops,
            glossary=first_glossary,
        )
        self._heartbeat = heartbeat
        terminal_status = HEARTBEAT_STATUS_COMPLETED
        set_stop_observer(heartbeat.note_stop)
        try:
            try:
                with ExitStack() as locks:
                    self._acquire_locks(locks)
                    require_no_migration(os.path.join(self._layout.root, PROGRESS_DB_FILENAME))
                    try:
                        self._execute(status, heartbeat)
                    except RunInterrupted as exc:
                        self._forced_interruption = exc.forced
                        raise
                    finally:
                        try:
                            self._finalize_run(status)
                        finally:
                            self._config.cache_manager.bind_review(None)
                            if self._progress_for_cache is not None:
                                self._progress_for_cache.close()
                                self._progress_for_cache = None
            except LockUnavailableError as e:
                self._config.logger.error(f"{e}; exiting - a later command will pick the work up.")
                self._record_problem(status, EXIT_TARGET_LOCKED, str(e))
            except ConfigValidationError as e:
                self._config.logger.error(f"Runtime configuration is invalid: {e}")
                self._record_problem(status, EXIT_CONFIG_ERROR, str(e))
            except (ProgressError, ReviewError) as e:
                if self._progress_kept:
                    self._config.logger.error(
                        f"{e}. Accepted progress already committed in this run was kept."
                    )
                else:
                    self._config.logger.error(f"{e}. Nothing was processed.")
                self._record_problem(status, EXIT_USAGE_ERROR, str(e))

        except RunInterrupted:
            terminal_status = HEARTBEAT_STATUS_INTERRUPTED
            self._record_problem(status, EXIT_INTERRUPTED, "run interrupted")
            raise
        except Exception:
            self._record_problem(status, EXIT_INTERNAL_ERROR, "unexpected run failure")
            raise
        finally:
            try:
                if is_shutdown_requested():
                    terminal_status = HEARTBEAT_STATUS_INTERRUPTED
                    self._record_problem(status, EXIT_INTERRUPTED, "run interrupted")
                    if not is_forced_stop():
                        publish_observed_stop()
                if is_forced_stop():
                    heartbeat.abort()
                elif heartbeat.started and not heartbeat.finalized:
                    heartbeat.set_problems(status.records)
                    heartbeat.finalize(
                        terminal_status,
                        EXIT_INTERRUPTED if terminal_status == HEARTBEAT_STATUS_INTERRUPTED else status.code,
                        stop_signal=lambda: current_signal_name() if is_shutdown_requested() else None,
                    )
                if is_shutdown_requested():
                    self._record_problem(status, EXIT_INTERRUPTED, "run interrupted")
            finally:
                set_stop_observer(None)
                if is_forced_stop() and not heartbeat.finalized:
                    heartbeat.abort()
        code = status.code
        log = self._config.logger.info if code == EXIT_SUCCESS else self._config.logger.error
        log(f"Run finished with exit code {code}")
        return code


def load_glossaries_for_target(
        target: RunTarget,
        file_ops,
        logger,
        *,
        cli_glossary: Optional[str] = None,
) -> Dict[Optional[str], GlossarySource]:
    """
    Load every glossary referenced by the target (plus CLI glossary for JSON).

    Args:
        target: Resolved run target.
        file_ops: File operations.
        logger: Logger.
        cli_glossary: ``--glossary`` for a lone JSON target.

    Returns:
        Map of absolute glossary path → source; ``None`` key is the empty glossary.
    """
    resolver = GlossaryResolver(file_ops, logger)
    found: Dict[Optional[str], GlossarySource] = {None: GlossarySource()}

    if not target.is_manifest:
        source = resolver.resolve(cli_glossary, target)
        found[source.path] = source
        # Lone JSON entries leave glossary_path as None; map None to the
        # resolved CLI / beside-target glossary (or empty).
        found[None] = source
        return found

    for entry in target.entries:
        path = entry.glossary_path
        if path in found:
            continue
        if path is None:
            continue
        found[path] = resolver.load_path(path)
    return found
