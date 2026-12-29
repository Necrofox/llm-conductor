# -*- coding: utf-8 -*-
import os
import threading
import time
from functools import partial
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Tuple,
)

from llm_conductor.constants import (
    FAILURE_KIND_REJECTED,
    HEARTBEAT_ACTIVITY_PROCESSING,
    HEARTBEAT_ACTIVITY_WAITING_API,
    INPUT_UNKNOWN,
    LEAF_SKIP_REASON_TRANSLATION_MISSING,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    PROGRESS_ORIGIN_CACHE,
    PROGRESS_ORIGIN_DEDUP,
    PROGRESS_ORIGIN_IMPORT,
    PROGRESS_ORIGIN_MODEL,
    PROGRESS_ORIGIN_RESUME,
    REJECTED_REPLIES_SUBDIR,
    REJECTED_REPLY_FILENAME_UNSAFE,
    REJECTED_REPLY_LABEL_MAX_BYTES,
    REJECTED_REPLY_LEAF_DIGEST_LENGTH,
    REJECTED_REPLY_LOG_LENGTH,
    REJECTED_REPLY_META_SUFFIX,
    REJECTED_REPLY_NO_FILE_LABEL,
    STAGE_TRANSFORM,
    STATISTICS_LOG_LEVELS,
    USAGE_NON_API_CACHE_HIT,
    USAGE_NON_API_DEDUP,
    USAGE_NON_API_RESUME,
)
from llm_conductor.core.api_client import (
    CallOutcome,
    build_model_payload,
    call_model_api,
)
from llm_conductor.core.io import safe_write_file
from llm_conductor.core.leaf_report import (
    hash_text,
    make_degraded,
    make_ok,
    make_skipped,
    make_source_stale,
    make_verify_skipped,
)
from llm_conductor.core.resume import (
    StageResumeSession,
    resolve_resume_value,
    stage_resume_identity_for_config,
)
from llm_conductor.core.shutdown import (
    begin_finalization,
    is_shutdown_requested,
    publish_observed_stop,
    raise_if_stop_requested,
)
from llm_conductor.exceptions import FileOperationError, RunInterrupted
from llm_conductor.l10n.context import (
    KeyPath,
    LinguisticContext,
    LinguisticHint,
)
from llm_conductor.l10n.descend import original_child
from llm_conductor.l10n.leaf_gate import LeafDisposition, classify_leaf_gate
from llm_conductor.l10n.native_acceptance import (
    BlockedLeaf,
    Candidate,
    CandidateSource,
    LeafAssessment,
    LeafDecision,
    Selection,
)
from llm_conductor.l10n.preview import (
    PreviewSelection,
    build_preview_record,
    format_prompt_preview,
)
from llm_conductor.l10n.request import assemble_leaf_request
from llm_conductor.l10n.tag_nesting import TagNestingRules
from llm_conductor.l10n.validation import ReplyValidationResult, validate_model_reply
from llm_conductor.utils import unmask_tags

if TYPE_CHECKING:
    from llm_conductor.interfaces import (
        HeartbeatProgressProtocol,
        LeafTransportProtocol,
        NativeTransportEndpointProtocol,
        ProcessorConfigProtocol,
        ProgressStorageProtocol,
    )


def count_string_leaves(data: Any, max_depth: int, current_depth: int = 0) -> int:
    """
    Count every string leaf of a tree with the same depth cut-off as traverse().

    Blank strings are included: they still enter ``_process_leaf`` and must
    advance the heartbeat fraction so percent can reach 100.

    Args:
        data: Root of the tree.
        max_depth: Same limit as ``[limits].max_recursion_depth``.
        current_depth: Depth of ``data`` (0 at the root).

    Returns:
        Number of string leaves that traverse() would hand to ``_process_leaf``.
    """
    if current_depth > max_depth:
        return 0
    if isinstance(data, dict):
        return sum(
            count_string_leaves(value, max_depth, current_depth + 1)
            for value in data.values()
        )
    if isinstance(data, list):
        return sum(
            count_string_leaves(value, max_depth, current_depth + 1)
            for value in data
        )
    if isinstance(data, str):
        return 1
    return 0


def _invoke(send: Callable[[], CallOutcome], heartbeat: Optional['HeartbeatProgressProtocol']) -> CallOutcome:
    if heartbeat is not None:
        heartbeat.set_activity(HEARTBEAT_ACTIVITY_WAITING_API)
    try:
        raise_if_stop_requested()
        return send()
    finally:
        if heartbeat is not None:
            heartbeat.set_activity(HEARTBEAT_ACTIVITY_PROCESSING)


def _finish_attempt(config: 'LeafTransportProtocol', operation: str, accepted: bool) -> bool:
    """Update the failure streak once per completed model call, after validation."""
    if accepted:
        config.circuit_breaker.record_success(operation)
        return False
    if not config.circuit_breaker.record_failure(operation):
        return False
    config.logger.error(
        f"Circuit breaker tripped for {operation}: consecutive failure threshold reached "
        "([resilience].max_consecutive_failures). Aborting the stage; already processed leaves are kept."
    )
    return True


class NativeLeafProcessor:
    """Run prepared leaves with the same transport boundary as recursive processing."""

    def __init__(self, config: 'LeafTransportProtocol', endpoint: 'NativeTransportEndpointProtocol',
                 heartbeat: Optional['HeartbeatProgressProtocol'] = None):
        self.config = config
        self.endpoint = endpoint
        self.heartbeat = heartbeat

    def process(self, assessment: LeafAssessment | BlockedLeaf, candidates: Iterable[Candidate]) -> Selection:
        """Process a run leaf after the caller has ordered and screened candidate sources."""
        raise_if_stop_requested()
        result = self._process_leaf(assessment, candidates)
        if self.heartbeat is not None:
            self.heartbeat.note_leaf()
        return result

    def _process_leaf(self, assessment: LeafAssessment | BlockedLeaf, candidates: Iterable[Candidate]) -> Selection:
        selected = assessment.select(candidates)
        if isinstance(assessment, BlockedLeaf) or selected.proof is None:
            return selected
        request = assessment.validator.request
        operation = OPERATION_TRANSLATION if request.stage == STAGE_TRANSFORM else OPERATION_VERIFICATION
        if selected.accepted:
            kind = USAGE_NON_API_RESUME
            if selected.source == CandidateSource.CACHE:
                kind = USAGE_NON_API_CACHE_HIT
            elif selected.source == CandidateSource.DEDUP:
                kind = USAGE_NON_API_DEDUP
            self.config.usage_ledger.record_non_api(operation, kind)
            return selected
        endpoint = self.endpoint
        body = request.payload
        if (request.protocol, request.endpoint, body['model']) != (endpoint.protocol, endpoint.endpoint, endpoint.model):
            raise ValueError('Transport endpoint does not match the prepared request.')
        if self.config.circuit_breaker.is_tripped(operation):
            return Selection(selected.decision, selected.rejected, breaker_tripped=True)
        endpoint.require_credentials(request.stage)
        runtime = {'api_type': request.protocol, 'api_url': request.endpoint, 'model': body['model'],
                   'api_key': endpoint.api_key, 'api_timeout': endpoint.timeout_seconds,
                   'max_retries': endpoint.max_attempts, 'retry_backoff_factor': endpoint.retry_backoff_base}
        send = partial(call_model_api, request.masked_text, operation, self.config, runtime, prepared_payload=body)
        outcome = _invoke(send, self.heartbeat)
        decision = LeafDecision(assessment, outcome)
        result = decision.answer.result
        if outcome.success and not result.accepted:
            self.config.metrics.record_rejection(operation)
            if outcome.usage_attempt_id is not None:
                self.config.usage_ledger.mark_attempt_rejected(
                    outcome.usage_attempt_id, failure_kind=result.reason or FAILURE_KIND_REJECTED)
        tripped = _finish_attempt(self.config, operation, result.accepted)
        return Selection(decision, selected.rejected, tripped)


class RecursiveProcessor:
    """
    Thread-safe recursive traversal of a JSON tree.

    Settings are read from the config once, in the constructor; the mutable
    run state (dedup index, statistics, auto-save counter) is guarded by
    one lock per structure.
    """

    def __init__(self, config: 'ProcessorConfigProtocol',
                 context_analyzer: 'LinguisticContext',
                 heartbeat: Optional['HeartbeatProgressProtocol'] = None,
                 *,
                 preview_prompts: bool = False,
                 preview_only: bool = False,
                 preview: Optional[PreviewSelection] = None,
                 verification_preliminary: bool = False,
                 resume: Optional[StageResumeSession] = None,
                 canonical_imports: Optional[Mapping[str, str]] = None):
        """
        Args:
            config: Processor-facing configuration.
            context_analyzer: Linguistic analyzer of key paths.
            heartbeat: Optional progress ticks (begin_stage / note_leaf).
            preview_prompts: Print the effective user prompt for each shown leaf.
            preview_only: Print and return the original text. No cache and no model call.
            preview: Optional path filter, limit, and JSONL sink. Filters emission only.
            verification_preliminary: Mark offline verification requests whose
                translation is not yet known.
            resume: Optional stage-local resume journal.
            canonical_imports: Imported answers keyed by full cache key. A hit
                is accepted as resume before the model and before the disk cache.
        """
        self.config = config
        self.preview_prompts = preview_prompts
        self.preview_only = preview_only
        self._preview = preview
        self._verification_preliminary = verification_preliminary
        self._resume = resume
        self._canonical_imports = dict(canonical_imports or {})
        self._tag_nesting = TagNestingRules.from_config(config.validation)

        self.logger = config.logger
        self.is_debug = config.is_debug_mode
        self.cache_enabled = config.cache_enabled
        self.dedup_enabled = config.value_deduplication_enabled
        self.cache_manager = config.cache_manager
        self.max_recursion_depth = config.max_recursion_depth
        self.dedup_log_interval = config.dedup_log_interval
        self._heartbeat = heartbeat

        self.context_analyzer = context_analyzer

        # {full cache key: (KeyPath, translated value)} - the same key as the
        # cache, because one text gets different hints on different paths.
        self._dedup_index: Dict[str, Tuple[KeyPath, Any]] = {}
        self._dedup_lock = threading.Lock()

        # Counts answers stored by model acceptance or resume. A separate lock, so
        # _stats_lock/_dedup_lock are never held during a slow save().
        self._autosave_lock = threading.Lock()
        self._leaves_since_save = 0

        # Processing statistics, guarded by _stats_lock
        self.stats = {
            'total_nodes': 0,
            'dict_nodes': 0,
            'list_nodes': 0,
            'leaf_nodes': 0,
            'processed_leaves': 0,
            'skipped_leaves': 0,
            'deduplicated_leaves': 0,
            'failed_leaves': 0,
            'max_depth_reached': 0
        }
        self._stats_lock = threading.Lock()

    def _note_resume_accepted(
        self, leaf_path: str, cache_key: Optional[str], accepted: str, *,
        origin: str, source_text: str, fingerprints: Optional[dict] = None,
    ) -> None:
        """Record an accepted leaf in the stage-resume journal when active."""
        if self._resume is None or cache_key is None:
            return
        self._resume.note_accepted(
            leaf_path, cache_key, accepted, origin=origin, input_text=source_text,
            fingerprints=fingerprints,
        )

    def build_dedup_index(self, data: Any):
        """
        Count the unique string values of a tree and log the number.

        The dedup index itself is filled in _process_leaf(): its key is the
        full request hash, known only once the hints of a path are analyzed.

        Args:
            data: Root of the tree.
        """
        if not self.dedup_enabled:
            return

        unique_values: set = set()

        def scan_node(node: Any):
            """Recursive tree scan for unique non-blank string leaves."""
            if isinstance(node, dict):
                for value in node.values():
                    scan_node(value)

            elif isinstance(node, list):
                for value in node:
                    scan_node(value)

            elif isinstance(node, str) and node.strip():
                unique_values.add(node)

        if self.config.is_debug_mode:
            self.config.logger.debug("Scanning tree for unique values (deduplication stats)...")

        scan_node(data)

        unique_count = len(unique_values)

        if self.config.is_debug_mode:
            self.config.logger.debug(f"Deduplication scan complete: {unique_count} unique values")
        else:
            self.config.logger.info(
                f"Deduplication: {unique_count} unique values found (indexed during processing)"
            )

    def _emit_preview(
            self,
            path: KeyPath,
            operation_type: str,
            linguistic_hints: List[LinguisticHint],
            masked_text: str,
            enhanced_config: dict,
            is_verification: bool,
    ) -> None:
        """Print and/or record one preview. A declined slot does not skip the leaf."""
        selection = self._preview
        captures = selection is not None and selection.captures
        if not self.preview_prompts and not captures:
            return
        if selection is not None and selection.captures and not selection.reserve(path.report_key()):
            return
        source = self.config.leaf_outcomes.active_file() or ""
        preliminary = is_verification and self._verification_preliminary
        record = build_preview_record(
            source, path, operation_type, linguistic_hints,
            build_model_payload(masked_text, enhanced_config),
            preliminary=preliminary,
        )
        if self.preview_prompts or (selection is not None and selection.stdout):
            print(format_prompt_preview(record))
        if selection is not None and selection.output_path:
            selection.add(record)

    def _maybe_auto_save(self, operation_type: str) -> None:
        """
        Flush every ``cache_auto_save_interval`` stored answers to disk.

        Count model answers and accepted resume hits after
        ``cache_manager.set()``, so a hard process kill does not erase them.
        An ordinary cache hit does not write an entry and needs no flush.
        ``interval <= 0`` disables the mechanism.

        The write itself is ordered against reordering inside
        ``CacheManager.save()`` (see ``_CacheWriteCoordinator``) — this
        method must not add its own write lock.

        Args:
            operation_type: OPERATION_TRANSLATION or OPERATION_VERIFICATION
                — which cache to save.
        """
        interval = self.config.cache_auto_save_interval
        if interval <= 0:
            return

        with self._autosave_lock:
            self._leaves_since_save += 1
            should_save = self._leaves_since_save >= interval
            if should_save:
                self._leaves_since_save = 0

        if should_save:
            if self.config.is_debug_mode:
                self.config.logger.debug(
                    f"Auto-save: {interval} new {operation_type} cache entries "
                    f"since last save, flushing to disk"
                )
            self.config.cache_manager.save(operation_type)

    @staticmethod
    def _preview_rejected_reply(masked_reply: str) -> str:
        """
        Format a rejected model reply for the WARNING log line.

        repr() surfaces literal newlines and other invisible characters
        that make the reply worth logging in the first place (the rejection
        reason alone does not show what the model actually wrote); masked_reply
        is the model's raw text, still carrying [Tn] markers, not the
        unmasked result - the markers are part of what the validator checked.

        Args:
            masked_reply: outcome.text of the rejected CallOutcome.

        Returns:
            repr() of the reply, truncated to REJECTED_REPLY_LOG_LENGTH.
        """
        truncated = len(masked_reply) > REJECTED_REPLY_LOG_LENGTH
        preview = repr(masked_reply[:REJECTED_REPLY_LOG_LENGTH])
        return preview + '...' if truncated else preview

    @staticmethod
    def _sanitize_rejected_reply_label(value: str) -> str:
        """
        Turn an arbitrary path fragment into one Windows/POSIX-safe label.

        Truncates to ``REJECTED_REPLY_LABEL_MAX_BYTES`` UTF-8 bytes without
        splitting a character. Empty input becomes
        ``REJECTED_REPLY_NO_FILE_LABEL``.
        """
        sanitized = value.strip() or REJECTED_REPLY_NO_FILE_LABEL
        for char in REJECTED_REPLY_FILENAME_UNSAFE:
            sanitized = sanitized.replace(char, '_')
        return sanitized.encode('utf-8')[:REJECTED_REPLY_LABEL_MAX_BYTES].decode('utf-8', errors='ignore')

    @staticmethod
    def build_rejected_reply_stem(
        *,
        relative_file: str,
        leaf: KeyPath,
        attempt_id: Optional[int],
        unique_suffix: str,
    ) -> str:
        """
        Build a unique dump stem under ``rejected/<operation>/``.

        Human labels (file + ``str(leaf)``) are for skimming only. Uniqueness
        and leaf identity come from the digest of ``leaf.report_key()``, the
        attempt id when present, and ``unique_suffix`` (typically ``time_ns``),
        so sanitize collisions and later runs sharing the log directory cannot
        overwrite an earlier dump.
        """
        file_label = RecursiveProcessor._sanitize_rejected_reply_label(relative_file)
        leaf_label = RecursiveProcessor._sanitize_rejected_reply_label(str(leaf))
        leaf_digest = hash_text(leaf.report_key())[:REJECTED_REPLY_LEAF_DIGEST_LENGTH]
        attempt_part = attempt_id if attempt_id is not None else 0
        return (
            f"{file_label}__{leaf_label}__{leaf_digest}"
            f"__a{attempt_part}__{unique_suffix}"
        )

    @staticmethod
    def build_rejected_reply_meta(
        *,
        relative_file: str,
        leaf: KeyPath,
        operation_type: str,
        attempt_id: Optional[int],
        dump_name: str,
    ) -> Dict[str, Any]:
        """JSON attribution sidecar for one rejected-reply dump."""
        return {
            'file': relative_file,
            'leaf': leaf.report_key(),
            'leaf_display': str(leaf),
            'operation': operation_type,
            'attempt_id': attempt_id,
            'dump': dump_name,
        }

    def _save_rejected_reply(
        self,
        path: KeyPath,
        operation_type: str,
        masked_reply: str,
        *,
        attempt_id: Optional[int] = None,
    ) -> None:
        """
        Persist the full masked reply under ``[logging].dir/rejected/``.

        Opt-in via ``[validation].save_rejected_replies``. Each dump gets a
        unique ``.txt`` name plus a ``.meta.json`` sidecar linking file, leaf
        ``report_key``, operation, and usage attempt id when available.
        Failures are logged and swallowed so rejection handling never raises
        from diagnostics I/O.

        Args:
            path: Leaf KeyPath for attribution and the skimmable label.
            operation_type: OPERATION_TRANSLATION or OPERATION_VERIFICATION.
            masked_reply: outcome.text of the rejected CallOutcome.
            attempt_id: UsageLedger attempt id when the HTTP call recorded one.
        """
        file_ops = self.config.file_ops
        log_dir = self.config.log_dir
        if file_ops is None or not log_dir:
            self.config.logger.warning(
                f"Cannot save rejected reply for {path}: log_dir or file_ops unavailable"
            )
            return

        relative_file = self.config.leaf_outcomes.active_file() or ''
        stem = self.build_rejected_reply_stem(
            relative_file=relative_file,
            leaf=path,
            attempt_id=attempt_id,
            unique_suffix=str(time.time_ns()),
        )
        dump_name = f"{stem}.txt"
        rejected_dir = os.path.join(log_dir, REJECTED_REPLIES_SUBDIR, operation_type)
        target = os.path.join(rejected_dir, dump_name)
        meta_target = os.path.join(rejected_dir, f"{stem}{REJECTED_REPLY_META_SUFFIX}")
        meta = self.build_rejected_reply_meta(
            relative_file=relative_file,
            leaf=path,
            operation_type=operation_type,
            attempt_id=attempt_id,
            dump_name=dump_name,
        )
        try:
            os.makedirs(rejected_dir, exist_ok=True)
            safe_write_file(
                target, masked_reply, f"rejected reply for {path}",
                file_ops, self.config.logger,
            )
            safe_write_file(
                meta_target, meta, f"rejected reply meta for {path}",
                file_ops, self.config.logger,
            )
        except FileOperationError as exc:
            self.config.logger.warning(
                f"Failed to save rejected reply for {path}: {exc}"
            )
        except OSError as exc:
            self.config.logger.warning(
                f"Failed to save rejected reply for {path}: {exc}"
            )

    def _process_leaf_body(
        self,
        value: str,
        path: KeyPath,
        process_func: Callable,
        glossary: dict,
        runtime_config: dict,
        original_data: Optional[Any],
        is_verification: bool
    ) -> str:
        """Body of ``_process_leaf``; the outer wrapper always notes the leaf."""
        operation_type = OPERATION_VERIFICATION if is_verification else OPERATION_TRANSLATION
        leaf_path = path.report_key()
        path_label = str(path)
        outcomes = self.config.leaf_outcomes
        rules = runtime_config.get('processing', self.config.processing)

        # Verify gates from sidecar / prior stage — never from value == original.
        # source_stale must run before blank/format-only skip: a blank or
        # placeholder-only draft still hides a changed original (#28).
        disposition = classify_leaf_gate(
            value=value,
            leaf_path=leaf_path,
            is_verification=is_verification,
            original_data=original_data,
            rules=rules,
            outcomes=outcomes,
        )
        if disposition is LeafDisposition.SOURCE_STALE:
            restored = original_data if isinstance(original_data, str) else value
            with self._stats_lock:
                self.stats['failed_leaves'] += 1
            outcomes.record(leaf_path, operation_type, make_source_stale(restored))
            self.config.logger.warning(
                f"Stale translation for {path_label}: original changed since "
                f"translate; restoring current original (no editor call)"
            )
            return restored

        if disposition is LeafDisposition.CONTENT_SKIP:
            with self._stats_lock:
                self.stats['skipped_leaves'] += 1
            outcomes.record(leaf_path, operation_type, make_skipped(value))
            return value

        if disposition is LeafDisposition.VERIFY_MISSING:
            with self._stats_lock:
                self.stats['skipped_leaves'] += 1
            outcomes.record(
                leaf_path,
                operation_type,
                make_verify_skipped(
                    value, reason=LEAF_SKIP_REASON_TRANSLATION_MISSING,
                ),
            )
            if self.config.is_debug_mode:
                self.config.logger.debug(
                    f"Skipping verification for {path_label}: translation_missing"
                )
            return value

        if disposition is LeafDisposition.VERIFY_DEGRADED:
            with self._stats_lock:
                self.stats['skipped_leaves'] += 1
            outcomes.record(leaf_path, operation_type, make_verify_skipped(value))
            if self.config.is_debug_mode:
                self.config.logger.debug(
                    f"Skipping verification for {path_label}: translation_degraded"
                )
            return value

        request = assemble_leaf_request(
            value=value,
            path=path,
            is_verification=is_verification,
            original_data=original_data,
            glossary=glossary,
            runtime_config=runtime_config,
            rules=rules,
            context_analyzer=self.context_analyzer,
            cache_manager=self.cache_manager,
            config=self.config,
        )
        glossary_string = request.glossary_string
        linguistic_hints = list(request.hints)
        masked_text = request.masked_text
        tag_map = request.tag_map
        request_prompt = request.request_prompt
        fingerprints = request.fingerprints
        cache_key = request.cache_key
        allowed_scripts = request.allowed_scripts
        prefix, core, suffix = request.prefix, request.core, request.suffix
        enhanced_config = runtime_config.copy()
        enhanced_config['prompt'] = request_prompt
        self._emit_preview(
            path, operation_type, linguistic_hints, masked_text, enhanced_config,
            is_verification,
        )
        if self.preview_only:
            return value

        tag_nesting = self._tag_nesting
        accepts_saved = None
        if tag_nesting is not None:
            location = f"{self._resume.relative_path} " if self._resume is not None else ""
            location += f"{operation_type} leaf {leaf_path}"
            tag_nesting = tag_nesting.for_input(core, self.logger, location)
            if tag_nesting is not None:
                accepts_saved = partial(tag_nesting.allows_saved, logger=self.logger, location=location)

        cache_manager = self.cache_manager
        canonical = self._canonical_imports.get(cache_key) if cache_key is not None else None
        if self._resume is not None and cache_key is not None:
            resumed = self._resume.lookup(leaf_path, cache_key)
            resumed = resolve_resume_value(
                cache_key, resumed, self._canonical_imports, accepts=accepts_saved,
            )
            if resumed is not None:
                if self.config.is_debug_mode:
                    self.config.logger.debug(f"Stage resume hit for {path}")
                with self._stats_lock:
                    self.stats['processed_leaves'] += 1
                outcomes.record(leaf_path, operation_type, make_ok(value, resumed))
                self.config.usage_ledger.record_non_api(
                    operation_type, USAGE_NON_API_RESUME
                )
                if self.cache_enabled and cache_manager is not None:
                    # The journal already passed the full request-key check.
                    cache_manager.set(
                        operation_type, cache_key, resumed,
                        {'original_key': [value, glossary_string],
                         'path': str(path), 'fingerprints': fingerprints},
                        source_value=value,
                    )
                    self._maybe_auto_save(operation_type)
                self._note_resume_accepted(
                    leaf_path, cache_key, resumed,
                    origin=PROGRESS_ORIGIN_IMPORT if resumed == canonical else PROGRESS_ORIGIN_RESUME,
                    source_text=value, fingerprints=fingerprints,
                )
                return resumed

        if self.cache_enabled and cache_manager is not None and cache_key is not None:
            had_cached_value = False

            def decode_cached_reply(cached_result: Any) -> Optional[str]:
                nonlocal had_cached_value
                if cached_result is None:
                    return None
                had_cached_value = True
                # A (bool, str) verification tuple comes back from JSON as a list.
                if isinstance(cached_result, (tuple, list)):
                    if len(cached_result) >= 2:
                        sanitized_result = cached_result[1]
                    else:
                        self.config.logger.warning(
                            f"Malformed tuple in cache for {path}: {cached_result!r}. "
                            f"Expected (bool, str), got {len(cached_result)} elements."
                        )
                        sanitized_result = cached_result[0] if cached_result else value
                else:
                    sanitized_result = cached_result

                if not isinstance(sanitized_result, str):
                    self.config.logger.error(
                        f"Cache returned non-string value for {path}: "
                        f"type={type(sanitized_result).__name__}, value={sanitized_result!r}. "
                        f"Clearing corrupted cache entry and reprocessing."
                    )
                    try:
                        cache_manager.delete(operation_type, cache_key)
                    except Exception as delete_error:  # noqa: BLE001 - continue with a fresh model call
                        self.config.logger.debug(f"Failed to delete cache entry: {delete_error}")
                    return None
                if accepts_saved is not None and not accepts_saved(sanitized_result, PROGRESS_ORIGIN_CACHE):
                    return None
                return sanitized_result

            cached_reply = cache_manager.get(operation_type, cache_key, decode=decode_cached_reply)
            if cached_reply is not None:
                if self.config.is_debug_mode:
                    self.config.logger.debug(f"Cache hit for {path}")
                with self._stats_lock:
                    self.stats['processed_leaves'] += 1
                outcomes.record(leaf_path, operation_type, make_ok(value, cached_reply, cache_hit=True))
                self.config.usage_ledger.record_non_api(operation_type, USAGE_NON_API_CACHE_HIT)
                self._note_resume_accepted(
                    leaf_path, cache_key, cached_reply, origin=PROGRESS_ORIGIN_CACHE,
                    source_text=value, fingerprints=fingerprints,
                )
                return cached_reply
            if not had_cached_value and self.config.is_debug_mode:
                # An unusable cached reply already has a diagnostic from the decoder.
                cache_manager.diagnose_miss(operation_type, value, fingerprints)

        if self.dedup_enabled and not is_verification and cache_key is not None:
            translated: Optional[Any] = None
            with self._dedup_lock:
                if cache_key in self._dedup_index:
                    _, translated = self._dedup_index[cache_key]

            if translated is not None and (
                accepts_saved is None or accepts_saved(translated, PROGRESS_ORIGIN_DEDUP)
            ):
                with self._stats_lock:
                    self.stats['deduplicated_leaves'] += 1

                    if self.stats['deduplicated_leaves'] % self.dedup_log_interval == 0:
                        self.config.logger.info(
                            f"Deduplication: {self.stats['deduplicated_leaves']} "
                            f"duplicate values reused"
                        )

                outcomes.record(
                    leaf_path, operation_type, make_ok(value, translated, dedup=True)
                )
                self.config.usage_ledger.record_non_api(
                    operation_type, USAGE_NON_API_DEDUP
                )
                self._note_resume_accepted(
                    leaf_path, cache_key, translated, origin=PROGRESS_ORIGIN_DEDUP,
                    source_text=value, fingerprints=fingerprints,
                )
                return translated


        try:
            outcome = _invoke(partial(process_func, masked_text, self.config, enhanced_config, ""), self._heartbeat)

            if not outcome.success:
                if self.config.is_debug_mode:
                    self.config.logger.warning(f"Model call failed for {path}: {outcome.failure_kind}")

                _finish_attempt(self.config, operation_type, False)

                with self._stats_lock:
                    self.stats['failed_leaves'] += 1

                outcomes.record(
                    leaf_path, operation_type, make_degraded(value, outcome.failure_kind)
                )
                return value

            unmask_result = unmask_tags(outcome.text, tag_map, self.config, rules=rules)

            validation = (
                validate_model_reply(
                    core, outcome.text, unmask_result.text, tag_map,
                    unmask_result.missing_markers, unmask_result.orphaned_markers,
                    glossary, self.config,
                    allowed_scripts=allowed_scripts, content_rules=rules,
                    tag_nesting=tag_nesting,
                )
                if self.config.validation.enabled
                else ReplyValidationResult(True, None, None)
            )

            if validation.warning:
                self.config.logger.warning(f"{path}: {validation.warning}")

            if not validation.accepted:
                reason_text = validation.reason or ''
                if validation.detail:
                    reason_text = f"{reason_text}[{validation.detail}]"
                self.config.logger.warning(
                    f"Rejected model reply for {path}: {reason_text}. "
                    f"Reply: {self._preview_rejected_reply(outcome.text)}"
                )
                if self.config.validation.save_rejected_replies:
                    self._save_rejected_reply(
                        path,
                        operation_type,
                        outcome.text,
                        attempt_id=outcome.usage_attempt_id,
                    )
                self.config.metrics.record_rejection(operation_type)

                _finish_attempt(self.config, operation_type, False)

                with self._stats_lock:
                    self.stats['failed_leaves'] += 1

                error_kind = validation.reason or FAILURE_KIND_REJECTED
                outcomes.record(
                    leaf_path, operation_type, make_degraded(value, error_kind)
                )
                # Reclassify by attempt id so concurrent leaves cannot race
                # on “last success” when validation rejects a paid reply.
                if outcome.usage_attempt_id is not None:
                    self.config.usage_ledger.mark_attempt_rejected(
                        outcome.usage_attempt_id, failure_kind=error_kind,
                    )
                return value

            _finish_attempt(self.config, operation_type, True)
            unmasked_result = prefix + unmask_result.text + suffix

            if self.cache_enabled and cache_manager is not None and cache_key is not None:
                metadata = {
                    'original_key': [value, glossary_string],
                    'path': str(path),
                    'fingerprints': fingerprints,
                }

                # Only the string is cached; a tuple would turn into a list on disk.
                cache_manager.set(
                    operation_type, cache_key, unmasked_result, metadata, source_value=value
                )

                self._maybe_auto_save(operation_type)

            if self.dedup_enabled and not is_verification and cache_key is not None:
                with self._dedup_lock:
                    self._dedup_index[cache_key] = (path, unmasked_result)

            with self._stats_lock:
                self.stats['processed_leaves'] += 1

            if not isinstance(unmasked_result, str):
                self.config.logger.error(
                    f"Internal error: unmasked_result is not a string for {path}: "
                    f"type={type(unmasked_result).__name__}, value={unmasked_result!r}. "
                    f"This indicates a bug in unmask_tags() or API client. "
                    f"Using original value as fallback."
                )
                outcomes.record(
                    leaf_path, operation_type, make_degraded(value, 'internal_error')
                )
                return value

            outcomes.record(leaf_path, operation_type, make_ok(value, unmasked_result))
            self._note_resume_accepted(
                leaf_path, cache_key, unmasked_result, origin=PROGRESS_ORIGIN_MODEL,
                source_text=value, fingerprints=fingerprints,
            )
            return unmasked_result

        except Exception as e:  # noqa: BLE001 - leaf degrades to the original value (§4.3)
            self.config.logger.error(f"Error processing leaf at {path}: {e}")

            if self.config.is_debug_mode:
                self.config.logger.error("Full traceback:", include_traceback=True)

            # Same decision class as CallOutcome.success=False / validator reject:
            # unexpected process_func failures feed the consecutive-failure streak.
            _finish_attempt(self.config, operation_type, False)

            with self._stats_lock:
                self.stats['failed_leaves'] += 1

            outcomes.record(
                leaf_path, operation_type, make_degraded(value, type(e).__name__)
            )
            return value

    def _process_leaf(
        self,
        value: str,
        path: KeyPath,
        process_func: Callable,
        glossary: dict,
        runtime_config: dict,
        original_data: Optional[Any],
        is_verification: bool
    ) -> str:
        """
        Process one string leaf: cache, dedup, tag masking, the model call
        and the model-reply sanity checks of llm_conductor/l10n/validation.py.

        Always returns a str: the CallOutcome of translate_key/verify_key is
        a transport format and never reaches the tree or the cache. A failed
        call, a reply the validator rejects, and an unexpected exception
        from process_func all feed config.circuit_breaker and are never
        cached; only an accepted reply updates the cache, the dedup index
        and resets the breaker's streak.

        Order matters: the glossary, the linguistic hints and the cache key
        are computed from the original, unmasked text; the model receives the
        masked text; the cache stores the unmasked reply. On verification,
        original_data is also masked into the {ORIGINAL_TEXT} reference
        block before the cache key is built, so the key already reflects it.

        Args:
            value: Leaf text.
            path: Path of the leaf.
            process_func: translate_key or verify_key.
            glossary: Glossary {term: translation}.
            runtime_config: Flat API parameters.

            original_data: source of the leaf (verification only).
            is_verification: True on the verification stage.

        Returns:
            The processed text, or the original value on any failure or
            rejection.
        """
        completed = False
        try:
            result = self._process_leaf_body(
                value, path, process_func, glossary, runtime_config,
                 original_data, is_verification,
            )
            if self._resume is not None:
                self._resume.discard_prior(path.report_key())
            completed = True
            return result
        finally:
            # An abandoned leaf must not count as finished work.
            if completed and self._heartbeat is not None:
                self._heartbeat.note_leaf()

    def traverse(
        self,
        data: Any,
        current_path: KeyPath,
        process_func: Callable,
        glossary: dict,
        runtime_config: dict,
        original_data: Optional[Any] = None,
        is_verification: bool = False,
        current_depth: int = 0
    ) -> Any:
        """
        Process a subtree recursively, preserving its structure and key order.

        The input is never mutated; a new tree is built. A subtree deeper than
        max_recursion_depth is returned unchanged. A stop request raises
        ``RunInterrupted`` before the node is processed.

        Args:
            data: Current node.
            current_path: Path of the node.
            process_func: Leaf function (translate_key / verify_key).
            glossary: Glossary {term: translation}.
            runtime_config: Flat API parameters.

            original_data: Matching node of the source (verification only).
            is_verification: True on the verification stage.
            current_depth: Depth of the node.

        Returns:
            Processed copy of the node, of the same type.
        """
        operation_type = OPERATION_VERIFICATION if is_verification else OPERATION_TRANSLATION
        if self.config.circuit_breaker.is_tripped(operation_type):
            # The trip itself was already logged once, from _process_leaf();
            # every subsequent node is returned unchanged, same as shutdown.
            return data

        if current_depth > self.max_recursion_depth:
            self.config.logger.error(
                f"Maximum recursion depth ({self.max_recursion_depth}) exceeded at {current_path}. "
                f"Returning original data."
            )
            with self._stats_lock:
                self.stats['max_depth_reached'] = max(
                    self.stats['max_depth_reached'],
                    current_depth
                )
            return data

        with self._stats_lock:
            self.stats['total_nodes'] += 1
            self.stats['max_depth_reached'] = max(self.stats['max_depth_reached'], current_depth)

        if is_shutdown_requested():
            raise_if_stop_requested()

        if isinstance(data, dict):
            with self._stats_lock:
                self.stats['dict_nodes'] += 1
            return self._traverse_dict(
                data, current_path, process_func, glossary,
                runtime_config,  original_data, is_verification,
                current_depth
            )

        elif isinstance(data, list):
            with self._stats_lock:
                self.stats['list_nodes'] += 1
            return self._traverse_list(
                data, current_path, process_func, glossary,
                runtime_config,  original_data, is_verification,
                current_depth
            )

        elif isinstance(data, str):
            with self._stats_lock:
                self.stats['leaf_nodes'] += 1
            return self._process_leaf(
                data, current_path, process_func, glossary,
                runtime_config,  original_data, is_verification
            )

        else:
            # Immutable primitives (int, float, bool, None)
            return data

    def _traverse_dict(
        self,
        data: dict,
        path: KeyPath,
        process_func: Callable,
        glossary: dict,
        runtime_config: dict,
        original_data: Optional[Any],
        is_verification: bool,
        depth: int
    ) -> dict:
        """
        Walk a dict, preserving key order.

        Returns:
            A new dict with processed values.
        """
        result = {}

        for key, value in data.items():
            child_path = path.append(key)
            original_value = original_child(
                original_data, key, is_verification=is_verification,
            )

            result[key] = self.traverse(
                data=value,
                current_path=child_path,
                process_func=process_func,
                glossary=glossary,
                runtime_config=runtime_config,
                original_data=original_value,
                is_verification=is_verification,
                current_depth=depth + 1
            )

        return result

    def _traverse_list(
        self,
        data: list,
        path: KeyPath,
        process_func: Callable,
        glossary: dict,
        runtime_config: dict,
        original_data: Optional[Any],
        is_verification: bool,
        depth: int
    ) -> list:
        """
        Walk a list, preserving element order.

        Returns:
            A new list with processed elements.
        """
        result = []

        for idx, value in enumerate(data):
            child_path = path.append(idx)
            original_value = original_child(
                original_data, idx, is_verification=is_verification,
            )

            result.append(
                self.traverse(
                    data=value,
                    current_path=child_path,
                    process_func=process_func,
                    glossary=glossary,
                    runtime_config=runtime_config,
                    original_data=original_value,
                    is_verification=is_verification,
                    current_depth=depth + 1
                )
            )

        return result

    def get_stats_summary(self) -> dict:
        """
        Return a thread-safe shallow copy of processing stats.

        Returns:
            Dict of processing metrics.
        """
        with self._stats_lock:
            return self.stats.copy()


def _open_resume_session(
    *,
    config: 'ProcessorConfigProtocol',
    stage_name: str,
    operation: str,
    input_data: Any,
    original_data: Any,
    runtime_config: dict,
    output_path: str,
    progress: 'ProgressStorageProtocol',
    relative_path: str,
    continue_stage: bool,
    input_kind: str = INPUT_UNKNOWN,
    input_kinds: Optional[Mapping[str, str]] = None,
) -> StageResumeSession:
    """
    Build the stage-resume journal; hard-fail ``--continue`` on fingerprint mismatch.

    Raises:
        FileOperationError: Fingerprint or operation mismatch on continue.
        ProgressError: Replacing an existing stage could not be snapshotted.
    """
    # Fingerprint the source so a changed original invalidates continue.
    identity = stage_resume_identity_for_config(
        operation=operation,
        runtime_config=runtime_config,
        input_data=input_data,
        original_data=original_data,
        default_processing=config.processing,
        default_allowed_scripts=config.validation.allowed_scripts,
    )

    tag_nesting = TagNestingRules.from_config(config.validation)

    def accepts_unvisited(path: str, source: str, answer: str) -> bool:
        assert tag_nesting is not None
        location = f"{relative_path} {operation} leaf {path}"
        check = tag_nesting.for_input(source, config.logger, location)
        return check is None or check.allows_saved(
            answer, PROGRESS_ORIGIN_RESUME, logger=config.logger, location=location,
        )

    return StageResumeSession(
        store=progress,
        source=input_data,
        stage=stage_name,
        operation=operation,
        relative_path=relative_path,
        run_fingerprint=identity.run_fingerprint,
        source_digest=identity.source_digest,
        components_json=identity.components_json,
        stage_path=output_path,
        file_ops=config.file_ops,
        logger=config.logger,
        continue_mode=continue_stage,
        save_interval=config.resume_save_interval,
        input_kind=input_kind,
        input_kinds=input_kinds,
        accepts_unvisited=accepts_unvisited if tag_nesting is not None else None,
    )


def _log_stopped_file(heartbeat: Optional['HeartbeatProgressProtocol'], logger) -> None:
    """Log that the current file walk ended because a stop was requested.

    ``leaves_done`` is the number of string leaves that returned a value.
    An abandoned in-flight leaf is not included. The same count is
    ``progress.leaves_done``.
    """
    if heartbeat is None:
        return
    progress = heartbeat.leaf_progress()
    if progress is None:
        return
    relative_path, stage, leaves_done = progress
    counted = 'leaf' if leaves_done == 1 else 'leaves'
    logger.warning(
        f"Stopped file {relative_path} during {stage} after {leaves_done} {counted}; "
        f"file processing was ended by the stop request."
    )
    heartbeat.mark_file_stop_logged()


def _print_recursive_statistics(
    stage_name: str,
    stats: dict,
    start_time: float,
    end_time: float,
    config: 'ProcessorConfigProtocol'
):
    """
    Log the traversal and leaf statistics of a finished stage.

    Args:
        stage_name: Stage name.
        stats: Snapshot from RecursiveProcessor.get_stats_summary().
        start_time: Stage start, time.time().
        end_time: Stage end, time.time().
        config: Supplies the logger and the log level.
    """
    if config.log_level not in STATISTICS_LOG_LEVELS:
        return

    duration = end_time - start_time

    config.logger.info(f"{stage_name.capitalize()} stage completed in {duration:.2f} seconds")

    config.logger.info(
        f"Tree statistics:\n"
        f"  Total nodes traversed: {stats['total_nodes']}\n"
        f"  - Dictionary nodes: {stats['dict_nodes']}\n"
        f"  - List nodes: {stats['list_nodes']}\n"
        f"  - Leaf nodes (strings): {stats['leaf_nodes']}\n"
        f"  Maximum depth reached: {stats['max_depth_reached']}"
    )

    config.logger.info(
        f"Leaf processing:\n"
        f"  Processed: {stats['processed_leaves']}\n"
        f"  Skipped (empty/format): {stats['skipped_leaves']}\n"
        f"  Deduplicated: {stats['deduplicated_leaves']}\n"
        f"  Failed: {stats['failed_leaves']}"
    )

    if stats['processed_leaves'] > 0 and duration > 0:
        avg_time = duration / stats['processed_leaves']
        speed = stats['processed_leaves'] / duration * 60

        config.logger.info(
            f"Performance:\n"
            f"  Average time per leaf: {avg_time:.4f} seconds\n"
            f"  Processing speed: {speed:.2f} leaves/minute"
        )

    if stats['failed_leaves'] > 0:
        failure_rate = stats['failed_leaves'] / stats['leaf_nodes'] * 100
        config.logger.warning(
            f"Warning: {stats['failed_leaves']} leaf(ves) failed processing ({failure_rate:.2f}%)"
        )


def process_stage_recursive(
    output_path: str,
    stage_name: str,
    input_data: Any,
    original_data: Any,
    process_func: Callable,
    is_verification: bool,
    config: 'ProcessorConfigProtocol',
    glossary: dict,
    config_prefix: str,
    runtime_config: dict,
    context_rules: Tuple = (),
    *,
    preview_prompts: bool = False,
    preview_only: bool = False,
    preview: Optional[PreviewSelection] = None,
    verification_preliminary: bool = False,
    heartbeat: Optional['HeartbeatProgressProtocol'] = None,
    continue_stage: bool = False,
    progress: Optional['ProgressStorageProtocol'] = None,
    relative_path: str = '',
    canonical_imports: Optional[Mapping[str, str]] = None,
    on_shutdown_checkpoint: Optional[Callable[[], None]] = None,
    input_kind: str = INPUT_UNKNOWN,
    input_kinds: Optional[Mapping[str, str]] = None,
) -> Any:
    """
    Run one pipeline stage over a JSON tree and write the stage output file.

    Args:
        output_path: Where the stage output file is written; its directory must exist.
        stage_name: STAGE_TRANSLATED or STAGE_REDACTED.
        input_data: Tree to process (any JSON value).
        original_data: source tree; glossary terms of the
            verification stage are matched against it.
        process_func: Leaf function (translate_key / verify_key).
        is_verification: True on the verification stage.
        config: Processor-facing configuration.
        glossary: Glossary {term: translation}.
        config_prefix: Cache type whose statistics are printed
            (OPERATION_TRANSLATION / OPERATION_VERIFICATION).
        runtime_config: Flat API parameters of the selected stage.
        preview: Path filter, limit, and JSONL sink for this stage. Emission only.
        verification_preliminary: Mark this stage's offline verification requests.
        heartbeat: Optional progress writer for begin_stage / note_leaf.
        continue_stage: When True, reuse matching leaves from the progress database.
        progress: Open progress store for this result root. None skips resume.
        relative_path: Portable file identity for the progress rows.
        canonical_imports: Imported answers for this work, keyed by full cache key.
        on_shutdown_checkpoint: Publish provenance after a successful graceful checkpoint.

    Returns:
        The processed tree, with the structure of input_data.
    """

    config.logger.info(f"Starting {stage_name} stage (recursive mode)...")

    resume_session: Optional[StageResumeSession] = None
    if not preview_only and output_path and progress is not None:
        resume_session = _open_resume_session(
            config=config,
            stage_name=stage_name,
            operation=config_prefix,
            input_data=input_data,
            original_data=original_data,
            runtime_config=runtime_config,
            output_path=output_path,
            progress=progress,
            relative_path=relative_path or os.path.basename(output_path),
            continue_stage=continue_stage,
            input_kind=input_kind,
            input_kinds=input_kinds,
        )

    context_analyzer = LinguisticContext(config, tuple(context_rules))
    processor = RecursiveProcessor(
        config, context_analyzer, heartbeat=heartbeat,
        preview_prompts=preview_prompts, preview_only=preview_only,
        preview=preview, verification_preliminary=verification_preliminary,
        resume=resume_session, canonical_imports=canonical_imports,
    )

    try:
        if not preview_only and not is_verification:
            config.leaf_outcomes.mark_translation_started()
        if config.value_deduplication_enabled and not is_verification:
            processor.build_dedup_index(input_data)
        elif is_verification and config.is_debug_mode:
            config.logger.debug("Deduplication disabled for verification stage")

        if heartbeat is not None:
            heartbeat.begin_stage(
                config_prefix,
                count_string_leaves(input_data, config.max_recursion_depth),
            )

        start_time = time.time()

        result_data = processor.traverse(
            data=input_data,
            current_path=KeyPath(segments=()),
            process_func=process_func,
            glossary=glossary,
            runtime_config=runtime_config,
            original_data=original_data,
            is_verification=is_verification,
            current_depth=0
        )

        end_time = time.time()

        if preview_only:
            return result_data

        if resume_session is not None:
            resume_session.flush(stage_tree=result_data)
            config.logger.info(f"Saved {stage_name} results to {output_path}")
        elif safe_write_file(output_path, result_data, f"{stage_name} output", config.file_ops, config.logger):
            config.logger.info(f"Saved {stage_name} results to {output_path}")
        else:
            config.logger.error(f"Failed to save {stage_name} results")

        _print_recursive_statistics(
            stage_name=stage_name,
            stats=processor.get_stats_summary(),
            start_time=start_time,
            end_time=end_time,
            config=config
        )

        config.cache_manager.print_stats(config_prefix)

        unknown_patterns = context_analyzer.get_unknown_patterns()
        if unknown_patterns:
            config.logger.warning(
                f"Encountered {len(unknown_patterns)} unknown key pattern(s) during processing. "
                f"Review WARNING logs for details and consider a [[rules]] entry in context.toml."
            )

            if config.is_debug_mode:
                config.logger.debug(
                    f"Unknown patterns: {', '.join(list(unknown_patterns)[:config.max_error_display])}")

        return result_data
    except RunInterrupted as exc:
        # Traversal and IO have released their locks before shutdown writes.
        if not exc.forced:
            begin_finalization()
            publish_observed_stop()
            _log_stopped_file(heartbeat, config.logger)
            if (resume_session is not None and resume_session.flush_for_shutdown()
                    and on_shutdown_checkpoint is not None):
                try:
                    on_shutdown_checkpoint()
                except (FileOperationError, OSError) as checkpoint_error:
                    config.logger.warning(f"Could not save shutdown provenance: {checkpoint_error}")
        raise
