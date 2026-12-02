# -*- coding: utf-8 -*-
"""
Read-only resume audit for ``run --dry-run --continue``.

Counts use ``assemble_leaf_request`` and ``stage_resume_identity_for_config``.
The audit does not open a writable progress connection, migrate pilot indexes,
or call the model.
"""
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import (
    Any,
    Callable,
    ContextManager,
    Dict,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from llm_conductor.cli.run_options import RunOptions
from llm_conductor.cli.targets import ResultLayout, TargetEntry
from llm_conductor.cli.verification_input import VerificationInputReader
from llm_conductor.constants import (
    EXIT_SUCCESS,
    EXIT_USAGE_ERROR,
    LEAF_ERROR_KIND_SOURCE_STALE,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    STAGE_REDACTED,
    STAGE_TRANSLATED,
)
from llm_conductor.core.progress_types import (
    FileStageHeader,
    ResumeAuditStage,
    StoredLeaf,
)
from llm_conductor.core.resume import (
    StageResumeIdentity,
    describe_resume_fingerprint_mismatch,
    resolve_resume_value,
    stage_mode,
    stage_resume_identity_for_config,
)
from llm_conductor.core.review import canonical_imported_answers
from llm_conductor.exceptions import FileOperationError, ProgressError
from llm_conductor.interfaces import (
    ResumeAuditConfigProtocol,
    ResumeAuditSourceProtocol,
)
from llm_conductor.l10n.context import ContextRule, KeyPath, LinguisticContext
from llm_conductor.l10n.descend import original_child
from llm_conductor.l10n.leaf_gate import LeafDisposition, classify_leaf_gate
from llm_conductor.l10n.request import assemble_leaf_request

AUDIT_MARK = '--continue audit:'
LEGACY_UNIMPORTED = (
    f'{AUDIT_MARK} an unimported pilot index under resume/ is not included. '
    'A real --continue imports it before reuse.'
)
LEGACY_ONLY = (
    f'{AUDIT_MARK} reading pilot resume indexes in memory. '
    'A real --continue imports them before reuse.'
)
MISS_NOTE = (
    f'{AUDIT_MARK} a resume miss means further processing; '
    'cache or dedup may satisfy it. This plan does not estimate API calls.'
)


class _UnknownTranslation:
    """A verification input the audit cannot know without running translation."""


@dataclass(frozen=True)
class FreshStageAudit:
    """No accepted header. Translation may still record known skips."""

    known_text: Dict[str, Optional[str]]

    @property
    def incompatible(self) -> bool:
        return False

    @property
    def misses(self) -> int:
        return 0


@dataclass(frozen=True)
class IncompatibleStageAudit:
    """Stored progress cannot be reused. No leaf was confirmed."""

    loaded: int
    reason: str

    @property
    def incompatible(self) -> bool:
        return True

    @property
    def misses(self) -> int:
        return 0

    @property
    def known_text(self) -> Dict[str, Optional[str]]:
        return {}


@dataclass(frozen=True)
class CountedStageAudit:
    """Key-checked leaves for one compatible file and stage."""

    loaded: int
    confirmed: int
    misses: int
    undetermined: int
    skipped: int
    known_text: Dict[str, Optional[str]]

    @property
    def incompatible(self) -> bool:
        return False


StageAudit = Union[FreshStageAudit, IncompatibleStageAudit, CountedStageAudit]


@dataclass
class _Tally:
    confirmed: int = 0
    misses: int = 0
    undetermined: int = 0
    skipped: int = 0
    known_text: Dict[str, Optional[str]] = field(default_factory=dict)


def _translation_status(
    config: ResumeAuditConfigProtocol,
    report_key: str,
    is_verification: bool,
    use_saved_translation_status: bool,
) -> Tuple[Optional[str], bool, bool, bool, bool]:
    if not is_verification or not use_saved_translation_status:
        return None, False, False, False, False
    outcomes = config.leaf_outcomes
    translation = outcomes.get_translation_record(report_key)
    source_hash = translation.source_hash if translation is not None else None
    return (
        source_hash,
        translation is not None,
        outcomes.sidecar_was_merged(),
        outcomes.is_translation_degraded(report_key),
        translation is not None and translation.error_kind == LEAF_ERROR_KIND_SOURCE_STALE,
    )


def _walk(
    *,
    data: Any,
    original_data: Any,
    is_verification: bool,
    runtime_config: Mapping[str, Any],
    mode: str,
    glossary: Mapping[str, str],
    context_rules: Tuple[Any, ...],
    config: ResumeAuditConfigProtocol,
    leaves: Mapping[str, StoredLeaf],
    canonical_imports: Mapping[str, str],
    use_saved_translation_status: bool,
    record_matches: bool,
    remember_text: bool,
) -> _Tally:
    tally = _Tally()
    rules = runtime_config.get('processing', config.processing)
    analyzer = LinguisticContext(config, tuple(context_rules))
    max_depth = config.max_recursion_depth

    def visit(value: Any, original: Any, path: KeyPath) -> None:
        report_key = path.report_key()
        if isinstance(value, _UnknownTranslation):
            tally.undetermined += 1
            return
        if not isinstance(value, str):
            return
        source_hash, recorded, merged, degraded, stale = _translation_status(
            config, report_key, is_verification, use_saved_translation_status,
        )
        disposition = classify_leaf_gate(
            value=value,
            is_verification=is_verification,
            original_data=original,
            rules=rules,
            translation_source_hash=source_hash,
            translation_recorded=recorded,
            sidecar_merged=merged,
            translation_degraded=degraded,
            translation_stale=stale,
        )
        if disposition is not LeafDisposition.PROCEED:
            if record_matches:
                tally.skipped += 1
            if remember_text:
                tally.known_text[report_key] = value
            return
        if not record_matches:
            if remember_text:
                tally.known_text[report_key] = None
            return
        request = assemble_leaf_request(
            value=value,
            path=path,
            is_verification=is_verification,
            original_data=original,
            glossary=glossary,
            runtime_config=runtime_config,
            mode=mode,
            rules=rules,
            context_analyzer=analyzer,
            cache_manager=config.cache_manager,
            config=config,
        )
        stored = leaves.get(report_key)
        key_matches = (
            stored is not None
            and request.cache_key is not None
            and stored.cache_key == request.cache_key
        )
        candidate = stored.value if key_matches and stored is not None else None
        accepted = (
            resolve_resume_value(request.cache_key, candidate, canonical_imports)
            if request.cache_key is not None else None
        )
        if accepted is not None:
            tally.confirmed += 1
            if remember_text:
                tally.known_text[report_key] = accepted
            return
        tally.misses += 1
        if remember_text:
            tally.known_text[report_key] = None

    def walk(node: Any, original: Any, path: KeyPath, depth: int) -> None:
        if depth > max_depth:
            return
        if isinstance(node, dict):
            for key, child in node.items():
                walk(
                    child,
                    original_child(original, key, is_verification=is_verification),
                    path.append(key),
                    depth + 1,
                )
            return
        if isinstance(node, list):
            for index, child in enumerate(node):
                walk(
                    child,
                    original_child(original, index, is_verification=is_verification),
                    path.append(index),
                    depth + 1,
                )
            return
        visit(node, original, path)

    walk(data, original_data, KeyPath(segments=()), 0)
    return tally


def project_known_values(
    data: Any,
    known: Mapping[str, Optional[str]],
    max_depth: int,
) -> Any:
    """
    Copy ``data``, replacing string leaves with known translations.

    A missing or unknown leaf becomes a sentinel. The original text is not
    substituted for an unknown translation.
    """
    def walk(node: Any, path: KeyPath, depth: int) -> Any:
        if depth > max_depth:
            return node
        if isinstance(node, dict):
            return {
                key: walk(child, path.append(key), depth + 1)
                for key, child in node.items()
            }
        if isinstance(node, list):
            return [
                walk(child, path.append(index), depth + 1)
                for index, child in enumerate(node)
            ]
        if isinstance(node, str):
            text = known.get(path.report_key())
            if text is None:
                return _UnknownTranslation()
            return text
        return node

    return walk(data, KeyPath(segments=()), 0)


def compatibility_reason(
    *,
    header: Optional[FileStageHeader],
    identity: StageResumeIdentity,
    operation: str,
    relative_path: str,
    stage: str,
) -> Optional[str]:
    """
    Return why a stored header cannot be reused.

    None means the local header is absent or the fingerprint matches.
    """
    if header is None:
        return None
    if header.relative_path != relative_path or header.stage != stage:
        return 'stored progress does not match this file and stage'
    if header.operation != operation:
        return (
            f'stored operation {header.operation!r} does not match '
            f'current operation {operation!r}'
        )
    if header.run_fingerprint != identity.run_fingerprint:
        return describe_resume_fingerprint_mismatch(
            header.components_json, identity.components,
        )
    return None


def audit_stage(
    *,
    relative_path: str,
    stage: str,
    operation: str,
    data: Any,
    original_data: Any,
    is_verification: bool,
    runtime_config: Mapping[str, Any],
    glossary: Mapping[str, str],
    context_rules: Tuple[Any, ...],
    config: ResumeAuditConfigProtocol,
    snapshot: ResumeAuditStage,
    use_saved_translation_status: bool,
    canonical_imports: Mapping[str, str],
) -> StageAudit:
    """
    Classify saved leaves for one file and stage.

    A fresh stage still records which translation leaves pass through unchanged
    so a later verification audit can tell a known skip from an unknown translation.
    A stored path the walk does not visit stays in ``loaded`` and is not a miss.
    """
    leaves = snapshot.leaves
    mode = stage_mode(runtime_config)
    identity = stage_resume_identity_for_config(
        operation=operation,
        runtime_config=runtime_config,
        mode=mode,
        input_data=data,
        original_data=original_data,
        default_processing=config.processing,
        default_allowed_scripts=config.validation.allowed_scripts,
    )
    reason = compatibility_reason(
        header=snapshot.header,
        identity=identity,
        operation=operation,
        relative_path=relative_path,
        stage=stage,
    )
    if reason is not None:
        return IncompatibleStageAudit(loaded=len(leaves), reason=reason)
    tally = _walk(
        data=data,
        original_data=original_data,
        is_verification=is_verification,
        runtime_config=runtime_config,
        mode=mode,
        glossary=glossary,
        context_rules=context_rules,
        config=config,
        leaves=leaves,
        canonical_imports=canonical_imports,
        use_saved_translation_status=use_saved_translation_status,
        record_matches=snapshot.header is not None or bool(canonical_imports),
        remember_text=not is_verification,
    )
    if snapshot.header is None and tally.confirmed == 0:
        return FreshStageAudit(known_text=tally.known_text)
    return CountedStageAudit(
        loaded=len(leaves),
        confirmed=tally.confirmed,
        misses=tally.misses,
        undetermined=tally.undetermined,
        skipped=tally.skipped,
        known_text=tally.known_text,
    )


def format_stage_audit(relative_path: str, stage: str, audit: StageAudit) -> str:
    """One log line for a file and stage."""
    if isinstance(audit, FreshStageAudit):
        return (
            f'{AUDIT_MARK} {relative_path} {stage}: no accepted progress; '
            'this stage would start fresh'
        )
    if isinstance(audit, IncompatibleStageAudit):
        return (
            f'{AUDIT_MARK} {relative_path} {stage}: '
            f'loaded {audit.loaded} candidate(s), none confirmed; {audit.reason}'
        )
    return (
        f'{AUDIT_MARK} {relative_path} {stage}: '
        f'loaded {audit.loaded} candidate(s), confirmed {audit.confirmed}, '
        f'resume miss {audit.misses}, undetermined {audit.undetermined}, '
        f'skipped {audit.skipped}'
    )


def verification_not_audited_line(relative_path: str) -> str:
    """Verification is not counted when translation would already fail the file."""
    return (
        f'{AUDIT_MARK} {relative_path} {STAGE_REDACTED}: not audited; '
        f'{relative_path} {STAGE_TRANSLATED} is incompatible, so this run would '
        'fail before verification'
    )


@dataclass(frozen=True)
class AuditJob:
    """Effective file settings prepared by the same resolver as a real run."""

    entry: TargetEntry
    options: RunOptions
    runtime_configs: Mapping[str, Mapping[str, Any]]
    glossary: Mapping[str, str]
    context_rules: Tuple[ContextRule, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, 'runtime_configs', MappingProxyType({
            operation: MappingProxyType(dict(runtime))
            for operation, runtime in self.runtime_configs.items()
        }))
        object.__setattr__(self, 'glossary', MappingProxyType(dict(self.glossary)))
        object.__setattr__(self, 'context_rules', tuple(self.context_rules))


class ResumeAuditor:
    """Coordinate a read-only audit without depending on the processing runner."""

    def __init__(
        self,
        config: ResumeAuditConfigProtocol,
        layout: ResultLayout,
        jobs: Sequence[AuditJob],
        open_source: Callable[[], ContextManager[ResumeAuditSourceProtocol]],
    ) -> None:
        self._config = config
        self._inputs = VerificationInputReader(config, layout)
        self._jobs = tuple(jobs)
        self._open_source = open_source

    def _emit(self, job: AuditJob, stage: str, audit: StageAudit) -> None:
        log = self._config.logger.error if audit.incompatible else self._config.logger.info
        log(format_stage_audit(job.entry.relative_path, stage, audit))

    def _stage(
        self,
        source: ResumeAuditSourceProtocol,
        job: AuditJob,
        *,
        stage: str,
        operation: str,
        data: Any,
        original: Any,
        canonical_imports: Mapping[str, str],
    ) -> StageAudit:
        result = audit_stage(
            relative_path=job.entry.relative_path, stage=stage, operation=operation,
            data=data, original_data=original,
            is_verification=operation == OPERATION_VERIFICATION,
            runtime_config=job.runtime_configs[operation], glossary=job.glossary,
            context_rules=job.context_rules, config=self._config,
            snapshot=source.fetch(job.entry.relative_path, stage),
            use_saved_translation_status=not job.options.translates,
            canonical_imports=canonical_imports,
        )
        self._emit(job, stage, result)
        return result

    def _blocked_verification(
        self, source: ResumeAuditSourceProtocol, job: AuditJob, original: Any,
    ) -> None:
        snapshot = source.fetch(job.entry.relative_path, STAGE_REDACTED)
        runtime = job.runtime_configs[OPERATION_VERIFICATION]
        identity = stage_resume_identity_for_config(
            operation=OPERATION_VERIFICATION, runtime_config=runtime,
            mode=stage_mode(runtime), input_data=original, original_data=original,
            default_processing=self._config.processing,
            default_allowed_scripts=self._config.validation.allowed_scripts,
        )
        reason = compatibility_reason(
            header=snapshot.header, identity=identity, operation=OPERATION_VERIFICATION,
            relative_path=job.entry.relative_path, stage=STAGE_REDACTED,
        )
        if reason is None:
            self._config.logger.warning(verification_not_audited_line(job.entry.relative_path))
        else:
            self._emit(job, STAGE_REDACTED, IncompatibleStageAudit(len(snapshot.leaves), reason))

    def _verification_tree(
        self,
        source: ResumeAuditSourceProtocol,
        job: AuditJob,
        original: Any,
        known: Mapping[str, Optional[str]],
    ) -> Any:
        if job.options.translates:
            return project_known_values(original, known, self._config.max_recursion_depth)
        saved = source.fetch(job.entry.relative_path, STAGE_TRANSLATED)
        return self._inputs.verification_input(job.entry, original, saved)

    def _audit_job(
        self, source: ResumeAuditSourceProtocol, job: AuditJob,
        canonical_imports: Mapping[str, str],
    ) -> Tuple[bool, bool]:
        original = self._inputs.original(job.entry)
        self._config.leaf_outcomes.set_active_file(job.entry.relative_path)
        known: Mapping[str, Optional[str]] = {}
        incompatible = False
        saw_miss = False
        if job.options.translates:
            result = self._stage(
                source, job, stage=STAGE_TRANSLATED, operation=OPERATION_TRANSLATION,
                data=original, original=original, canonical_imports=canonical_imports,
            )
            known = result.known_text
            incompatible = result.incompatible
            saw_miss = result.misses > 0
        if job.options.verifies:
            if incompatible:
                self._blocked_verification(source, job, original)
            else:
                tree = self._verification_tree(source, job, original, known)
                result = self._stage(
                    source, job, stage=STAGE_REDACTED, operation=OPERATION_VERIFICATION,
                    data=tree, original=original, canonical_imports=canonical_imports,
                )
                incompatible = result.incompatible
                saw_miss = saw_miss or result.misses > 0
        return incompatible, saw_miss

    def run(self) -> int:
        """Report confirmed reuse and return 2 for unreadable or incompatible state.

        Uses one source snapshot for candidates and canonical imported answers.
        No API calls, run locks, accepted-state writes, or cache IO are performed.

        Returns:
            EXIT_SUCCESS for a compatible plan, otherwise EXIT_USAGE_ERROR.
        """
        logger = self._config.logger
        try:
            with self._open_source() as source:
                if source.unimported_legacy:
                    logger.info(LEGACY_UNIMPORTED)
                if source.legacy_only:
                    logger.info(LEGACY_ONLY)
                canonical = canonical_imported_answers(source.read_work())
                incompatible = False
                saw_miss = False
                for job in self._jobs:
                    failed, missed = self._audit_job(source, job, canonical)
                    incompatible = incompatible or failed
                    saw_miss = saw_miss or missed
                if saw_miss:
                    logger.info(MISS_NOTE)
                return EXIT_USAGE_ERROR if incompatible else EXIT_SUCCESS
        except (ProgressError, FileOperationError) as exc:
            logger.error(f"{exc}. Nothing was processed.")
            return EXIT_USAGE_ERROR
