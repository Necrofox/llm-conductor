# -*- coding: utf-8 -*-
"""
Review-package commands and undo for one result root.

Export and applying import/undo exclude other writers; previews take no work
locks. Review commands never call the model. Import commits accepted edits
in one SQLite transaction; undo reconciles caches after restoration.
"""
from __future__ import annotations

import os
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from llm_conductor.cli.cache_reconcile import reconcile_caches
from llm_conductor.cli.context_file import ContextSource
from llm_conductor.cli.glossary import GlossarySource
from llm_conductor.cli.paths import validate_package_path, validate_preview_output
from llm_conductor.cli.run_options import RunOptions
from llm_conductor.cli.targets import ResultLayout, RunTarget, TargetEntry
from llm_conductor.cli.validators import validate_runtime_config
from llm_conductor.cli.verification_input import require_usable_translation
from llm_conductor.cli.work_inputs import WorkInputs, stored_segments
from llm_conductor.constants import (
    CACHE_LOCK_FILENAME,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    PROGRESS_DB_FILENAME,
    REVIEW_PREVIEW_KIND,
    REVIEW_PREVIEW_SCHEMA_VERSION,
    STAGE_REDACTED,
    STAGE_TRANSLATED,
)
from llm_conductor.core.cache import build_sampling_identity
from llm_conductor.core.io import safe_read_file
from llm_conductor.core.locking import FileLock
from llm_conductor.core.progress import (
    ProgressStore,
    load_committed_work,
    load_review_snapshot,
)
from llm_conductor.core.progress_types import (
    ApplyPlan,
    LeafDelete,
    LeafUpdate,
    WorkLeaf,
)
from llm_conductor.core.resume import (
    build_run_fingerprint,
    source_fingerprint,
)
from llm_conductor.core.review import (
    ReviewEdit,
    ReviewPackage,
    ReviewRecord,
    affected_views,
    build_apply_plan,
    build_undo_plan,
    classify_edits,
    index_leaves,
    package_document,
    parse_review_package,
)
from llm_conductor.exceptions import (
    FileOperationError,
    ProgressError,
    ReviewError,
    RunInterrupted,
)
from llm_conductor.interfaces import (
    FileOperationsProtocol,
    Logger,
    ProcessorConfigProtocol,
    RuntimeConfigFactoryProtocol,
)
from llm_conductor.l10n.context import KeyPath, LinguisticContext
from llm_conductor.l10n.request import assemble_leaf_request
from llm_conductor.l10n.tag_nesting import TagNestingRules
from llm_conductor.l10n.validation import mask_review_answer, validate_model_reply
from llm_conductor.utils import split_boundary_whitespace, unmask_tags


@dataclass(frozen=True)
class ReviewValidationContext:
    """Dependencies and effective profiles for validating one import."""

    config: ProcessorConfigProtocol
    inputs: WorkInputs
    factories: Mapping[str, RuntimeConfigFactoryProtocol]
    glossaries: Mapping[Optional[str], GlossarySource]
    contexts: Mapping[Optional[str], ContextSource]
    default_options: RunOptions
    bootstrap_llm: str
    is_manifest: bool


def _export_records(inputs: WorkInputs, leaves: Sequence[WorkLeaf]) -> List[ReviewRecord]:
    records = []
    for leaf in leaves:
        texts = inputs.resolve_for_export(leaf)
        records.append(ReviewRecord(
            relative_path=leaf.relative_path,
            stage=leaf.stage,
            leaf_path=stored_segments(leaf.leaf_path),
            cache_key=leaf.cache_key,
            revision=leaf.revision,
            input_digest=leaf.input_digest,
            run_fingerprint=leaf.run_fingerprint,
            source=texts.source,
            reference=texts.reference,
            baseline=leaf.value,
            answer=leaf.value,
        ))
    return records


def _runtime_for_edit(context: ReviewValidationContext, entry: TargetEntry,
                      stage: str) -> Tuple[Dict[str, Any], str]:
    profile_path = entry.llm_config_path or context.bootstrap_llm
    factory = context.factories[profile_path]
    if stage == STAGE_TRANSLATED:
        operation = OPERATION_TRANSLATION
        runtime = dict(factory.get_stage_config(OPERATION_TRANSLATION))
    else:
        operation = OPERATION_VERIFICATION
        runtime = dict(factory.get_stage_config(OPERATION_VERIFICATION))
    return validate_runtime_config(runtime, context.config, operation), operation


def _validate_answer(
    config: ProcessorConfigProtocol,
    runtime: Mapping[str, Any],
    record: ReviewRecord,
    current: str,
    glossary: Mapping[str, str],
    tag_nesting: Optional[TagNestingRules],
) -> None:
    rules = runtime['processing']
    _, source_core, _ = split_boundary_whitespace(current)
    _, answer_core, _ = split_boundary_whitespace(record.answer)
    if tag_nesting is not None:
        location = f"{record.relative_path} stage {record.stage} leaf {record.leaf_path_key}"
        tag_nesting = tag_nesting.for_input(source_core, config.logger, location)
    try:
        masked_answer, answer_map = mask_review_answer(source_core, answer_core, rules)
    except ValueError as exc:
        raise ReviewError(
            f"protected fragments changed in {record.relative_path} stage {record.stage} "
            f"leaf {record.leaf_path_key}: {exc}"
        ) from exc
    if not config.validation.enabled:
        return
    outcome = unmask_tags(masked_answer, answer_map, config, rules=rules)
    validation = validate_model_reply(
        source_core,
        masked_answer,
        outcome.text,
        answer_map,
        outcome.missing_markers,
        outcome.orphaned_markers,
        dict(glossary),
        config,
        allowed_scripts=tuple(runtime.get('allowed_scripts', config.validation.allowed_scripts)),
        content_rules=rules,
        tag_nesting=tag_nesting,
    )
    if not validation.accepted:
        reason = validation.reason or "rejected"
        if validation.detail:
            reason = f"{reason}[{validation.detail}]"
        raise ReviewError(
            f"review answer for {record.relative_path} stage {record.stage} "
            f"leaf {record.leaf_path_key} failed content validation: {reason}"
        )


class ReviewValidator:
    """Validate edits with preparation cached only for this command."""

    def __init__(self, context: ReviewValidationContext) -> None:
        self._context = context
        self._analyzers: Dict[Optional[str], LinguisticContext] = {}
        self._source_digests: Dict[str, str] = {}
        self._prepared: Dict[Tuple[str, str], Tuple[Dict[str, Any], str]] = {}
        self._tag_nesting = TagNestingRules.from_config(context.config.validation)

    def _analyzer_for(self, entry: TargetEntry) -> LinguisticContext:
        if entry.context_path not in self._analyzers:
            source = self._context.contexts.get(entry.context_path, ContextSource())
            self._analyzers[entry.context_path] = LinguisticContext(self._context.config, tuple(source.rules))
        return self._analyzers[entry.context_path]

    def _prepared_for(self, entry: TargetEntry, stage: str) -> Tuple[Dict[str, Any], str]:
        identity = (entry.relative_path, stage)
        if identity not in self._prepared:
            context = self._context
            config = context.config
            runtime, operation = _runtime_for_edit(context, entry, stage)
            if entry.source_path not in self._source_digests:
                self._source_digests[entry.source_path] = source_fingerprint(context.inputs.source_tree(entry))
            fingerprint = build_run_fingerprint(
                operation_type=operation,
                model=runtime['model'],
                system_prompt=runtime['system_prompt'],
                prompt_template=runtime['prompt'],
                sampling_identity=build_sampling_identity(runtime),
                api_url=runtime.get('api_url', ''),
                allowed_scripts=tuple(runtime.get('allowed_scripts', config.validation.allowed_scripts)),
                content_identity=tuple(runtime['processing'].identity),
                source_digest=self._source_digests[entry.source_path],
            )
            self._prepared[identity] = runtime, fingerprint
        return self._prepared[identity]

    def validate(self, edit: ReviewEdit) -> None:
        """Check one current request and answer, preserving per-leaf validation.

        Raises:
            ReviewError: Identity, input text, or the edited answer is invalid.
            FileOperationError: A required input cannot be read.
        """
        context = self._context
        config = context.config
        record = edit.record
        if record.source is None:
            raise ReviewError("review edit has unavailable source text; restore its inputs and export again")
        entry = context.inputs.entry(record.relative_path)
        runtime, fingerprint = self._prepared_for(entry, record.stage)
        if fingerprint != record.run_fingerprint:
            raise ReviewError(
                f"profile or source no longer matches the exported review for "
                f"{record.relative_path} stage {record.stage} leaf {record.leaf_path_key}"
            )
        texts = context.inputs.resolve(edit.leaf)
        current, original = texts.source, texts.reference
        if current is None or current != record.source or original != record.reference:
            raise ReviewError(
                f"source or reference no longer matches the exported review for "
                f"{record.relative_path} stage {record.stage} leaf {record.leaf_path_key}"
            )
        glossary = context.glossaries.get(entry.glossary_path, GlossarySource())
        request = assemble_leaf_request(
            value=current,
            path=KeyPath(record.leaf_path),
            is_verification=record.stage == STAGE_REDACTED,
            original_data=original,
            glossary=glossary.terms,
            runtime_config=runtime,
            rules=runtime['processing'],
            context_analyzer=self._analyzer_for(entry),
            cache_manager=config.cache_manager,
            config=config,
        )
        if request.cache_key != record.cache_key:
            raise ReviewError(
                f"request identity no longer matches the exported review for "
                f"{record.relative_path} stage {record.stage} leaf {record.leaf_path_key}"
            )
        if (self._tag_nesting is not None and record.stage == STAGE_REDACTED
                and entry.draft_path is None and original is not None):
            require_usable_translation(
                self._tag_nesting, original, current,
                f"{record.relative_path} verification leaf {record.leaf_path_key}",
            )
        _validate_answer(config, runtime, record, current, glossary.terms, self._tag_nesting)


@contextmanager
def hold_work(target_path: str, result_root: str) -> Iterator[None]:
    """Hold the target and result-root locks for one review command."""
    if not os.path.isdir(result_root):
        raise ProgressError(
            f"no accepted progress at {os.path.join(result_root, PROGRESS_DB_FILENAME)}"
        )
    with ExitStack() as locks:
        locks.enter_context(FileLock(target_path))
        locks.enter_context(FileLock(
            os.path.join(result_root, CACHE_LOCK_FILENAME), create=True,
        ))
        yield


def export_work(
    config: ProcessorConfigProtocol,
    target: RunTarget,
    layout: ResultLayout,
    package_path: str,
    *,
    files: frozenset[str] = frozenset(),
    stages: frozenset[str] = frozenset(),
) -> None:
    """
    Write a review package for the committed progress of this work.

    Raises:
        ReviewError: A committed file or leaf identity is malformed.
        ProgressError: Progress is missing.
        LockUnavailableError: Another command holds this work.
    """
    with hold_work(target.path, layout.root):
        leaves, committed_files = load_committed_work(layout.root, config.file_ops)
        known_files = set(committed_files).union(entry.relative_path for entry in target.entries)
        unknown = files - known_files
        if unknown:
            raise ReviewError('Unknown --file selector(s) for this work: ' + ', '.join(map(repr, sorted(unknown))))
        inputs = WorkInputs(target, layout, leaves, config.file_ops, config.logger)
        validate_package_path(
            package_path,
            input_paths=[inputs.export_source_path(path) for path in committed_files],
            reserved_dirs=(),
        )
        selected = [leaf for leaf in leaves if (not files or leaf.relative_path in files)
                    and (not stages or leaf.stage in stages)]
        records = _export_records(inputs, selected)
        parent = os.path.dirname(package_path)
        if parent:
            config.file_ops.create_directory(parent)
        config.file_ops.write_json_atomic(package_path, package_document(records))
    config.logger.info(f"Exported {len(records)} review record(s) to {package_path}")


@dataclass(frozen=True)
class ImportResult:
    """The validated apply plan and the classification of package records."""

    plan: ApplyPlan
    direct_edits: tuple[ReviewRecord, ...]
    unchanged: tuple[ReviewRecord, ...]


def report_import(result: ImportResult, *, dry_run: bool, details: bool) -> None:
    """Print the human-readable import result."""
    plan = result.plan
    action = 'Planned' if dry_run else 'Applied'
    print(f'{action} import: {len(result.direct_edits)} direct edit(s), {len(plan.updates)} answer update(s), '
          f'{len(plan.deletes)} verification reset(s), {len(result.unchanged)} unchanged record(s) skipped.')
    print('Cache unchanged. Output views require publication with run --continue.'
          if plan.updates else 'Cache and output views unchanged.')
    for path, stage in affected_views(plan):
        print(f'  Stale view: {path} stage {stage}')
    if details:
        groups: tuple[tuple[str, Sequence[LeafUpdate | LeafDelete]], ...] = (
            ('Update', plan.updates), ('Reset', plan.deletes))
        for label, rows in groups:
            for row in sorted(rows, key=lambda r: (r.relative_path, r.stage, r.leaf_path)):
                print(f'  {label}: {row.relative_path} stage {row.stage} leaf {row.leaf_path}')


def import_preview_document(result: ImportResult) -> dict[str, Any]:
    """Render the validated package and its planned SQLite operations as JSON data."""
    direct = {(row.relative_path, row.stage, row.leaf_path_key) for row in result.direct_edits}
    groups = {
        'direct_edits': direct,
        'propagated_updates': {(row.relative_path, row.stage, row.leaf_path) for row in result.plan.updates} - direct,
        'verification_resets': {(row.relative_path, row.stage, row.leaf_path) for row in result.plan.deletes},
        'unchanged_records': {(row.relative_path, row.stage, row.leaf_path_key) for row in result.unchanged},
    }
    return {
        'kind': REVIEW_PREVIEW_KIND,
        'schema_version': REVIEW_PREVIEW_SCHEMA_VERSION,
        'status': 'ok',
        **{
            name: [{'relative_path': path, 'stage': stage, 'leaf_path': list(stored_segments(leaf))}
                   for path, stage, leaf in sorted(identities)]
            for name, identities in groups.items()
        },
        'affected_views': [{'relative_path': path, 'stage': stage} for path, stage in affected_views(result.plan)],
        'counts': {
            **{name: len(identities) for name, identities in groups.items()},
            'answer_updates': len(result.plan.updates),
        },
    }


def import_work(
    config: ProcessorConfigProtocol,
    target: RunTarget,
    layout: ResultLayout,
    package_path: str,
    *,
    factories: Mapping[str, RuntimeConfigFactoryProtocol],
    glossaries: Mapping[Optional[str], GlossarySource],
    contexts: Mapping[Optional[str], ContextSource],
    default_options: RunOptions,
    bootstrap_llm: str,
    dry_run: bool = False,
    preview_output: str | None = None,
) -> ImportResult:
    """
    Apply edited answers from a review package.

    Unchanged records are ignored. Any invalid edit rejects the whole package
    before the database is modified. The LLM cache is not written.

    Raises:
        ReviewError: The package or an edit is not acceptable.
        ProgressError: Progress is missing or a row changed during apply.
        LockUnavailableError: Another command holds this work.
    """
    with nullcontext() if dry_run else hold_work(target.path, layout.root):
        loaded = safe_read_file(
            package_path, "review package", config.file_ops, config.logger,
            critical=True, as_text=False,
        )
        package = parse_review_package(loaded)
        snapshot = load_review_snapshot(layout.root, config.file_ops)
        leaves = snapshot.leaves
        inputs = WorkInputs(target, layout, leaves, config.file_ops, config.logger)
        if preview_output is not None:
            committed_files = sorted({path for path, _stage in snapshot.headers})
            validate_preview_output(
                preview_output,
                input_paths=[inputs.export_source_path(path) for path in committed_files],
                reserved_dirs=(),
            )
        context = ReviewValidationContext(
            config, inputs,
            factories, glossaries, contexts, default_options, bootstrap_llm, target.is_manifest,
        )
        validator = ReviewValidator(context)
        leaves_by_identity = index_leaves(leaves)
        edits: List[ReviewEdit] = []
        unchanged: List[ReviewRecord] = []
        errors = []
        answers: Dict[str, str] = {}
        for record in package.records:
            try:
                candidates = classify_edits(ReviewPackage((record,)), leaves_by_identity)
                for candidate in candidates:
                    validator.validate(candidate)
                if candidates:
                    previous = answers.get(record.cache_key)
                    if previous is not None and previous != record.answer:
                        raise ReviewError('different edited answers for one full cache key')
                    answers[record.cache_key] = record.answer
                    edits.extend(candidates)
                else:
                    unchanged.append(record)
            except (ReviewError, FileOperationError) as exc:
                errors.append(f'{record.relative_path} stage {record.stage} '
                              f'leaf {record.leaf_path_key}: {exc}')
        if errors:
            raise ReviewError('Package is entirely inapplicable; nothing was imported:\n' + '\n'.join(errors))
        try:
            plan = build_apply_plan(edits, leaves)
            for rows in (plan.updates, plan.deletes):
                for row in rows:
                    stored_segments(row.leaf_path)
        except ReviewError as exc:
            raise ReviewError(f'Package is entirely inapplicable; nothing was imported:\n{exc}') from exc
        if not dry_run and (plan.updates or plan.deletes):
            store = ProgressStore.open_existing(layout.root, config.file_ops, config.logger)
            try:
                store.apply_review(plan)
            except (KeyboardInterrupt, RunInterrupted):
                current = store.review_snapshot().journal
                if current is not None and (snapshot.journal is None or
                                           current.operation_id != snapshot.journal.operation_id):
                    print('Database import already committed; output views still require publication.')
                raise
            finally:
                store.close()
        return ImportResult(plan, tuple(edit.record for edit in edits), tuple(unchanged))


def undo_work(target: RunTarget, layout: ResultLayout, file_ops: FileOperationsProtocol, logger: Logger, *,
              dry_run: bool = False, details: bool = False, cache_enabled: bool = True) -> None:
    """Restore the last import without consulting external stage inputs.

    Raises:
        ReviewError: Undo is unavailable or conflicts with subsequent progress.
        ProgressError: The snapshot or restoration cannot be persisted.
    """
    if not os.path.isdir(layout.root):
        raise ProgressError(f'No accepted progress at {layout.root}')
    lock = nullcontext() if dry_run else FileLock(
        os.path.join(layout.root, CACHE_LOCK_FILENAME), create=True)
    with lock:
        layout.check_owner(target.path, file_ops, logger)
        snapshot = load_review_snapshot(layout.root, file_ops)
        plan = build_undo_plan(snapshot)
        translated = sum(row.stage == STAGE_TRANSLATED for row in plan.restores)
        verified = len(plan.restores) - translated
        if dry_run:
            print(f'Planned undo: restore {translated} translation answer(s), {verified} verification result(s).')
            writes = [row for row in snapshot.cache_writes if row.operation_id == plan.operation_id or row.revoked]
            cache_action = ('reconciliation will run after apply' if cache_enabled
                            else 'cache access disabled; cleanup will remain pending')
            print(f'Cache: {sum(row.confirmed for row in writes)} confirmed key registration(s), '
                  f'{sum(not row.confirmed for row in writes)} unresolved write intention(s); '
                  f'{cache_action}. No cache files were read.')
            for directory in sorted({row.directory for row in writes}):
                print(f'  Cache cleanup: {directory}')
        else:
            store = ProgressStore.open_existing(layout.root, file_ops, logger)
            try:
                try:
                    plan = store.undo_import()
                except (KeyboardInterrupt, RunInterrupted):
                    if store.review_snapshot().journal is None:
                        print('Database restoration already committed; pending cache cleanup is preserved.')
                    raise
                print(f'Applied undo: restored {translated} translation answer(s), {verified} verification result(s); '
                      'database restoration committed.')
                if cache_enabled:
                    deferred = reconcile_caches(store, file_ops, logger, held_directories=(layout.root,))
                else:
                    deferred = tuple(sorted({row.directory for row in store.cache_obligations() if row.revoked}))
                if deferred:
                    print('Warning: database restored; cache cleanup remains pending: ' + ', '.join(deferred))
                else:
                    print('Cache reconciliation complete.')
            finally:
                store.close()
        for path, stage in plan.stale:
            print(f'  Stale view: {path} stage {stage}; publish with run --continue.')
        if details:
            for row in plan.restores:
                print(f'  Restore: {row.relative_path} stage {row.stage} leaf {row.leaf_path}')
