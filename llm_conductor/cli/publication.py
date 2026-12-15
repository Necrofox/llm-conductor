"""Publish accepted work without inference, cache IO or progress mutation."""
from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Mapping, Sequence

from llm_conductor.cli.draft_validate import (
    compare_draft_markers,
    compare_json_structure,
)
from llm_conductor.cli.paths import is_inside
from llm_conductor.cli.run_options import RunOptions
from llm_conductor.cli.targets import ResultLayout, RunTarget, TargetEntry
from llm_conductor.cli.work_inputs import stored_segments
from llm_conductor.cli.work_lock import hold_work
from llm_conductor.constants import (
    EXIT_INTERRUPTED,
    EXIT_SUCCESS,
    EXIT_USAGE_ERROR,
    INPUT_ACCEPTED_TRANSLATION,
    INPUT_FROZEN_DRAFT,
    INPUT_TRANSLATED_VIEW,
    INPUT_UNKNOWN,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    PUBLICATION_ACCEPTED,
    PUBLICATION_ACCEPTED_MISSING,
    PUBLICATION_BLOCKED,
    PUBLICATION_ERROR,
    PUBLICATION_IN_PROGRESS,
    PUBLICATION_INPUT_MISSING,
    PUBLICATION_KIND,
    PUBLICATION_MISSING,
    PUBLICATION_REPORT_FILENAME,
    PUBLICATION_SCHEMA_VERSION,
    PUBLICATION_SKIPPED,
    PUBLICATION_SUCCESS,
    PUBLICATION_UNUSABLE,
    STAGE_FINAL,
    STAGE_REDACTED,
    STAGE_TRANSLATED,
)
from llm_conductor.core.io import safe_read_file
from llm_conductor.core.progress import load_review_snapshot
from llm_conductor.core.progress_types import ReviewSnapshot
from llm_conductor.core.publication import (
    FilePublication,
    PublicationAnswer,
    build_file_publication,
)
from llm_conductor.core.resume import (
    compatibility_reason,
    leaf_input_digest,
    resolve_resume_value,
    source_fingerprint,
    stage_resume_identity_for_config,
)
from llm_conductor.core.review import canonical_imported_answers, string_at
from llm_conductor.exceptions import (
    FileDurabilityError,
    FileOperationError,
    ProgressError,
    RunInterrupted,
    TargetError,
)
from llm_conductor.interfaces import (
    ContentRulesProtocol,
    FileOperationsProtocol,
    GlossaryPatternCacheProtocol,
    Logger,
    PublicationConfigProtocol,
    RequestIdentityProtocol,
    RuntimeConfigFactoryProtocol,
    ValidationConfigProtocol,
)
from llm_conductor.l10n.context import ContextRule, KeyPath, LinguisticContext
from llm_conductor.l10n.request import assemble_leaf_request
from llm_conductor.l10n.tag_nesting import TagNestingRules


@dataclass(frozen=True)
class PublicationContext:
    """Command-local dependencies with no inference managers."""

    logger: Logger
    file_ops: FileOperationsProtocol
    is_debug_mode: bool
    validation: ValidationConfigProtocol
    processing: ContentRulesProtocol
    max_recursion_depth: int
    glossary_patterns_cache: GlossaryPatternCacheProtocol
    request_identity: RequestIdentityProtocol


@dataclass(frozen=True)
class PublicationJob:
    """Resolved profile, resources and stage selection for one file."""

    entry: TargetEntry
    options: RunOptions
    factory: RuntimeConfigFactoryProtocol
    glossary: Mapping[str, str]
    context_rules: tuple[ContextRule, ...]


class PublicationPlanner:
    """Prove local candidates using a single accepted snapshot."""

    def __init__(self, config: PublicationConfigProtocol, snapshot: ReviewSnapshot) -> None:
        self._config = config
        self._snapshot = snapshot
        if any(not isinstance(leaf.value, str) for leaf in snapshot.leaves):
            raise ProgressError('Accepted progress contains a non-string answer')
        self._canonical = canonical_imported_answers(snapshot.leaves)
        self._leaves = {
            (leaf.relative_path, leaf.stage, leaf.leaf_path): leaf for leaf in snapshot.leaves
        }
        self._tag_nesting = TagNestingRules.from_config(config.validation)

    def plan(self, job: PublicationJob, layout: ResultLayout) -> FilePublication:
        """Validate inputs and return a final tree without reading stage views.

        Raises:
            ProgressError: Accepted state is incompatible with current requests.
            FileOperationError: A required original or draft is unreadable.
            TargetError: Original or draft input violates the input contract.
        """
        config, entry = self._config, job.entry
        source = safe_read_file(entry.source_path, 'input data', config.file_ops,
                                config.logger, critical=True)
        if source is None:
            raise TargetError(f'{entry.relative_path}: input contains null data')
        draft = None
        if entry.draft_path is not None:
            draft = safe_read_file(entry.draft_path, 'draft data', config.file_ops,
                                   config.logger, critical=True)
            problems = compare_json_structure(source, draft)
            if not problems:
                problems = compare_draft_markers(source, draft, job.factory.processing)
            if problems:
                raise TargetError(f'{entry.relative_path}: invalid frozen draft: ' + '; '.join(map(str, problems)))
        runtimes: dict[str, dict] = {}
        checked: set[str] = set()
        analyzer = LinguisticContext(config, job.context_rules)
        translations: dict[str, PublicationAnswer] = {}
        verifications: dict[str, PublicationAnswer] = {}

        def runtime(stage: str) -> dict:
            operation = OPERATION_TRANSLATION if stage == STAGE_TRANSLATED else OPERATION_VERIFICATION
            if stage not in runtimes:
                runtimes[stage] = job.factory.get_stage_config(operation)
            return runtimes[stage]

        def check_stage(stage: str) -> None:
            if stage in checked:
                return
            active = runtime(stage)
            operation = OPERATION_TRANSLATION if stage == STAGE_TRANSLATED else OPERATION_VERIFICATION
            identity = stage_resume_identity_for_config(
                operation=operation, runtime_config=active, input_data=source,
                original_data=source, default_processing=config.processing,
                default_allowed_scripts=config.validation.allowed_scripts,
            )
            reason = compatibility_reason(
                header=self._snapshot.headers.get((entry.relative_path, stage)), identity=identity,
                operation=operation, relative_path=entry.relative_path, stage=stage,
            )
            if reason is not None:
                raise ProgressError(f'{entry.relative_path} {stage}: incompatible accepted progress: {reason}')
            for leaf in self._snapshot.leaves:
                if leaf.relative_path == entry.relative_path and leaf.stage == stage:
                    segments = stored_segments(leaf.leaf_path)
                    if string_at(source, segments) is None:
                        raise ProgressError(f'{entry.relative_path} {stage}: invalid accepted leaf {leaf.leaf_path}')
            checked.add(stage)

        def accepted(stage: str, path: KeyPath, value: str, original: str) -> PublicationAnswer:
            check_stage(stage)
            leaf = self._leaves.get((entry.relative_path, stage, path.report_key()))
            if leaf is None:
                return PublicationAnswer(PUBLICATION_MISSING, reason=PUBLICATION_ACCEPTED_MISSING)
            location = f'{entry.relative_path} {stage} leaf {path.report_key()}'
            if stage == STAGE_REDACTED:
                frozen = entry.draft_path is not None
                if leaf.input_kind not in (INPUT_UNKNOWN, INPUT_ACCEPTED_TRANSLATION,
                                           INPUT_TRANSLATED_VIEW, INPUT_FROZEN_DRAFT):
                    raise ProgressError(f'{location}: unknown verification provenance')
                if leaf.input_kind != INPUT_UNKNOWN and (leaf.input_kind == INPUT_FROZEN_DRAFT) != frozen:
                    raise ProgressError(f'{location}: incompatible verification provenance')
            request = assemble_leaf_request(
                value=value, path=path, is_verification=stage == STAGE_REDACTED,
                original_data=original if stage == STAGE_REDACTED else None,
                glossary=job.glossary, runtime_config=runtime(stage),
                rules=job.factory.processing, context_analyzer=analyzer,
                cache_manager=config.request_identity, config=config,
            )
            if leaf.cache_key != request.cache_key or (
                leaf.input_digest is not None and leaf.input_digest != leaf_input_digest(value)
            ):
                raise ProgressError(f'{location}: incompatible full request or input digest')
            check = self._tag_nesting.for_input(request.core, config.logger, location) if self._tag_nesting else None
            answer = resolve_resume_value(
                leaf.cache_key, leaf.value, self._canonical,
                accepts=(lambda answer, origin: check.allows_saved(
                    answer, origin, logger=config.logger, location=location,
                )) if check is not None else None,
            )
            if answer is None:
                return PublicationAnswer(PUBLICATION_MISSING, reason=PUBLICATION_UNUSABLE)
            return PublicationAnswer(PUBLICATION_ACCEPTED, answer)

        if job.options.translates:
            check_stage(STAGE_TRANSLATED)
        if job.options.verifies:
            check_stage(STAGE_REDACTED)

        def walk(node: Any, path: KeyPath, depth: int) -> None:
            if depth > config.max_recursion_depth:
                return
            if isinstance(node, dict):
                for key, child in node.items():
                    walk(child, path.append(key), depth + 1)
            elif isinstance(node, list):
                for index, child in enumerate(node):
                    walk(child, path.append(index), depth + 1)
            elif isinstance(node, str):
                key = path.report_key()
                # Frozen verification is independent of the translation profile.
                if entry.draft_path is not None:
                    frozen_input = string_at(draft, path.segments)
                    assert frozen_input is not None
                    verification = (
                        accepted(STAGE_REDACTED, path, frozen_input, node)
                        if job.factory.processing.accepts(frozen_input)
                        else PublicationAnswer(PUBLICATION_SKIPPED)
                    )
                    verifications[key] = verification
                    if verification.value is not None:
                        return
                translated_leaf = self._leaves.get((entry.relative_path, STAGE_TRANSLATED, key))
                translation = PublicationAnswer(PUBLICATION_SKIPPED)
                if job.factory.processing.accepts(node):
                    if job.options.translates or translated_leaf is not None:
                        translation = accepted(STAGE_TRANSLATED, path, node, node)
                    else:
                        translation = PublicationAnswer(PUBLICATION_MISSING, reason=PUBLICATION_ACCEPTED_MISSING)
                translations[key] = translation
                if not job.options.verifies or entry.draft_path is not None:
                    return
                verification_input = (
                    translation.value if translation.value is not None else (
                        node if translation.status == PUBLICATION_SKIPPED else None
                    )
                )
                if verification_input is None:
                    if (entry.relative_path, STAGE_REDACTED, key) in self._leaves:
                        raise ProgressError(f'{entry.relative_path} {STAGE_REDACTED} leaf {key}: '
                                            'cannot prove accepted verification input')
                    verifications[key] = PublicationAnswer(PUBLICATION_BLOCKED, reason=PUBLICATION_INPUT_MISSING)
                elif not job.factory.processing.accepts(verification_input):
                    verifications[key] = PublicationAnswer(PUBLICATION_SKIPPED)
                else:
                    verifications[key] = accepted(STAGE_REDACTED, path, verification_input, node)

        walk(source, KeyPath(), 0)
        result = build_file_publication(
            source, relative_path=entry.relative_path, output_path=layout.stage_path(STAGE_FINAL, entry),
            stage=job.options.stage, translations=translations, verifications=verifications,
            translates=job.options.translates, verifies=job.options.verifies,
            max_depth=config.max_recursion_depth,
        )
        if entry.draft_path:
            result.report['draft_digest'] = source_fingerprint(draft)
        return result


def _guard_outputs(paths: Sequence[str], protected: Sequence[str], root: str,
                   reserved_dirs: Sequence[str] = ()) -> None:
    for index, path in enumerate(paths):
        resolved = os.path.normcase(os.path.realpath(path))
        if not is_inside(resolved, os.path.realpath(root)):
            raise TargetError(f'Publication output escapes the result directory: {path}')
        if any(is_inside(resolved, os.path.realpath(directory)) for directory in reserved_dirs):
            raise TargetError(f'Publication output overlaps a cache or log directory: {path}')
        for other in (*protected, *paths[:index]):
            aliases = resolved == os.path.normcase(os.path.realpath(other))
            if not aliases:
                try:
                    aliases = os.path.samefile(path, other)
                except OSError:
                    pass
            if aliases:
                raise TargetError(f'Publication output must not overwrite protected data: {other}')


def publish_work(
    config: PublicationConfigProtocol,
    target: RunTarget,
    layout: ResultLayout,
    jobs: Sequence[PublicationJob],
    *,
    protected_paths: Sequence[str],
    reserved_dirs: Sequence[str] = (),
    details: bool = False,
) -> None:
    """Publish one consistent accepted snapshot under the normal work locks.

    Raises:
        ProgressError: Progress is missing, corrupt or incompatible.
        TargetError: An input, owner or output path is invalid.
        FileOperationError: A requested publication cannot be written.
        LockUnavailableError: Another writer holds the work.
        RunInterrupted: Publication was interrupted.
    """
    report_path = os.path.join(layout.root, PUBLICATION_REPORT_FILENAME)
    with hold_work(target.path, layout.root):
        layout.check_owner(target.path, config.file_ops, config.logger)
        layout.check_disjoint(target)
        snapshot = load_review_snapshot(layout.root, config.file_ops)
        planner = PublicationPlanner(config, snapshot)
        outputs = [layout.stage_path(STAGE_FINAL, job.entry) for job in jobs]
        final_root = os.path.join(os.path.realpath(layout.root), STAGE_FINAL)
        for path in outputs:
            if not is_inside(os.path.realpath(path), final_root):
                raise TargetError(f'Publication output must stay inside the final directory: {path}')
        # Include every existing internal file, including SQLite and inference evidence.
        internal = [os.path.join(directory, name) for directory, _, names in os.walk(layout.root)
                    for name in names if os.path.join(directory, name) not in (*outputs, report_path)]
        _guard_outputs([*outputs, report_path], [*protected_paths, *internal], layout.root, reserved_dirs)
        _guard_outputs(outputs, [report_path], layout.root)
        plans = [planner.plan(job, layout) for job in jobs]
        counts = ('accepted_translation', 'accepted_verification', 'skipped', 'missing',
                  'fallback_translation', 'fallback_original')
        document: dict[str, Any] = {
            'kind': PUBLICATION_KIND, 'schema_version': PUBLICATION_SCHEMA_VERSION,
            'publication_id': uuid.uuid4().hex, 'created_at': datetime.now(UTC).isoformat(),
            'target': target.path, 'result_root': layout.root, 'status': PUBLICATION_IN_PROGRESS,
            'complete': all(plan.report['complete'] for plan in plans),
            'summary': {name: sum(plan.report[name] for plan in plans) for name in counts},
            'files': [plan.report for plan in plans], 'errors': [],
        }
        document['summary'].update(files_total=len(plans), files_written=0,
                                   excluded_subtrees=sum(len(plan.report['excluded_subtrees']) for plan in plans))
        document['summary']['missing_by_stage'] = {
            stage: sum(plan.report['stages'].get(stage, {}).get(PUBLICATION_MISSING, 0) for plan in plans)
            for stage in (STAGE_TRANSLATED, STAGE_REDACTED)
        }
        document['summary']['output_origins'] = {
            origin: sum(plan.report['output_origins'][origin] for plan in plans)
            for origin in plans[0].report['output_origins']
        } if plans else {}
        layout.claim_owner(target.path, config.file_ops, config.logger)
        config.file_ops.write_json_atomic(report_path, document, use_timeout=False)
        try:
            for plan in plans:
                path = plan.report['output_path']
                config.file_ops.create_directory(os.path.dirname(path))
                try:
                    config.file_ops.write_json_atomic(path, plan.tree, use_timeout=False)
                except FileDurabilityError:
                    plan.report['written'] = True
                    document['summary']['files_written'] += 1
                    raise
                plan.report['written'] = True
                document['summary']['files_written'] += 1
            document.update(status=PUBLICATION_SUCCESS, exit_code=EXIT_SUCCESS)
            config.file_ops.write_json_atomic(report_path, document, use_timeout=False)
        except (OSError, FileOperationError, KeyboardInterrupt, RunInterrupted) as exc:
            interrupted = isinstance(exc, (KeyboardInterrupt, RunInterrupted))
            document.update(status=PUBLICATION_ERROR, exit_code=EXIT_INTERRUPTED if interrupted else EXIT_USAGE_ERROR)
            document['errors'].append({'category': 'interrupted' if interrupted else 'io', 'message': str(exc)})
            try:
                config.file_ops.write_json_atomic(report_path, document, use_timeout=False)
            except (OSError, FileOperationError) as report_error:
                config.logger.error(f'Cannot finalize publication report {report_path}: {report_error}')
            raise
    state = 'complete' if document['complete'] else 'incomplete'
    summary = document['summary']
    config.logger.info(f'Published {len(plans)} file(s): {state}; missing {summary["missing"]}, '
                       f'by stage {summary["missing_by_stage"]}; '
                       f'translation fallback {summary["fallback_translation"]}, '
                       f'original fallback {summary["fallback_original"]}. Report: {report_path}')
    if details:
        for plan in plans:
            for issue in plan.report['issues']:
                config.logger.info(f'{issue["relative_path"]} {issue["stage"]} '
                                   f'leaf {issue["leaf_path"]}: {issue["reason"]} → {issue["output_origin"]}')
