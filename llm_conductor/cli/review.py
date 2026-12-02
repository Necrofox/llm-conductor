# -*- coding: utf-8 -*-
"""
Export and import of the review package for one result root.

Both commands hold the same work locks as a processing run. They do not call
the model and do not write the LLM cache. Import commits accepted edits in
one SQLite transaction.
"""
from __future__ import annotations

import os
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from llm_conductor.cli.context_file import ContextSource
from llm_conductor.cli.glossary import GlossarySource
from llm_conductor.cli.paths import validate_package_path
from llm_conductor.cli.run_options import RunOptions
from llm_conductor.cli.targets import ResultLayout, RunTarget, TargetEntry
from llm_conductor.cli.validators import validate_runtime_config
from llm_conductor.cli.work_inputs import WorkInputs, stored_segments
from llm_conductor.constants import (
    CACHE_LOCK_FILENAME,
    MODE_VERIFICATION,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    PROGRESS_DB_FILENAME,
    STAGE_REDACTED,
    STAGE_TRANSLATED,
)
from llm_conductor.core.cache import build_sampling_identity
from llm_conductor.core.io import safe_read_file
from llm_conductor.core.locking import FileLock
from llm_conductor.core.progress import ProgressStore, load_committed_leaves
from llm_conductor.core.progress_types import WorkLeaf
from llm_conductor.core.resume import (
    build_run_fingerprint,
    source_fingerprint,
)
from llm_conductor.core.review import (
    ReviewEdit,
    ReviewRecord,
    build_apply_plan,
    classify_edits,
    index_leaves,
    package_document,
    parse_review_package,
)
from llm_conductor.exceptions import ProgressError, ReviewError
from llm_conductor.interfaces import (
    ProcessorConfigProtocol,
    RuntimeConfigFactoryProtocol,
)
from llm_conductor.l10n.context import KeyPath, LinguisticContext
from llm_conductor.l10n.request import assemble_leaf_request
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
    options = RunOptions.for_entry(entry) if context.is_manifest else context.default_options
    profile_path = entry.llm_config_path or context.bootstrap_llm
    factory = context.factories[profile_path]
    if stage == STAGE_TRANSLATED:
        operation = OPERATION_TRANSLATION
        runtime = dict(factory.get_translation_config_for_mode(options.translation_mode))
        runtime['mode'] = options.translation_mode
    else:
        operation = OPERATION_VERIFICATION
        runtime = dict(factory.get_verification_config())
        runtime['mode'] = MODE_VERIFICATION
    return validate_runtime_config(runtime, context.config, operation), operation


def _validate_answer(
    config: ProcessorConfigProtocol,
    runtime: Mapping[str, Any],
    record: ReviewRecord,
    current: str,
    glossary: Mapping[str, str],
) -> None:
    rules = runtime['processing']
    _, source_core, _ = split_boundary_whitespace(current)
    _, answer_core, _ = split_boundary_whitespace(record.answer)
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
    )
    if not validation.accepted:
        reason = validation.reason or "rejected"
        if validation.detail:
            reason = f"{reason}[{validation.detail}]"
        raise ReviewError(
            f"review answer for {record.relative_path} stage {record.stage} "
            f"leaf {record.leaf_path_key} failed content validation: {reason}"
        )


def _check_edit(context: ReviewValidationContext, edit: ReviewEdit,
                analyzer: LinguisticContext) -> None:
    config = context.config
    record = edit.record
    if record.source is None:
        raise ReviewError("review edit has unavailable source text; restore its inputs and export again")
    entry = context.inputs.entry(record.relative_path)
    runtime, operation = _runtime_for_edit(context, entry, record.stage)
    source_tree = context.inputs.source_tree(entry)
    fingerprint = build_run_fingerprint(
        operation_type=operation,
        model=runtime['model'],
        system_prompt=runtime['system_prompt'],
        prompt_template=runtime['prompt'],
        mode=runtime['mode'],
        sampling_identity=build_sampling_identity(runtime),
        api_url=runtime.get('api_url', ''),
        allowed_scripts=tuple(runtime.get('allowed_scripts', config.validation.allowed_scripts)),
        content_identity=tuple(runtime['processing'].identity),
        source_digest=source_fingerprint(source_tree),
    )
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
        mode=runtime['mode'],
        rules=runtime['processing'],
        context_analyzer=analyzer,
        cache_manager=config.cache_manager,
        config=config,
    )
    if request.cache_key != record.cache_key:
        raise ReviewError(
            f"request identity no longer matches the exported review for "
            f"{record.relative_path} stage {record.stage} leaf {record.leaf_path_key}"
        )
    _validate_answer(config, runtime, record, current, glossary.terms)


def _validate_edits(context: ReviewValidationContext, edits: Tuple[ReviewEdit, ...]) -> None:
    analyzers: Dict[Optional[str], LinguisticContext] = {}
    for edit in edits:
        entry = context.inputs.entry(edit.record.relative_path)
        analyzer = analyzers.get(entry.context_path)
        if analyzer is None:
            source = context.contexts.get(entry.context_path, ContextSource())
            analyzer = LinguisticContext(context.config, tuple(source.rules))
            analyzers[entry.context_path] = analyzer
        _check_edit(context, edit, analyzer)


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
) -> None:
    """
    Write a review package for the committed progress of this work.

    Raises:
        ReviewError: A committed file or leaf identity is malformed.
        ProgressError: Progress is missing.
        LockUnavailableError: Another command holds this work.
    """
    with hold_work(target.path, layout.root):
        leaves = load_committed_leaves(layout.root, config.file_ops)
        inputs = WorkInputs(target, layout, leaves, config.file_ops, config.logger)
        validate_package_path(
            package_path,
            input_paths=[inputs.export_source_path(leaf.relative_path) for leaf in leaves],
            reserved_dirs=(),
        )
        records = _export_records(inputs, leaves)
        parent = os.path.dirname(package_path)
        if parent:
            config.file_ops.create_directory(parent)
        config.file_ops.write_json_atomic(package_path, package_document(records))
    config.logger.info(f"Exported {len(records)} review record(s) to {package_path}")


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
) -> None:
    """
    Apply edited answers from a review package.

    Unchanged records are ignored. Any invalid edit rejects the whole package
    before the database is modified. The LLM cache is not written.

    Raises:
        ReviewError: The package or an edit is not acceptable.
        ProgressError: Progress is missing or a row changed during apply.
        LockUnavailableError: Another command holds this work.
    """
    applied = 0
    with hold_work(target.path, layout.root):
        loaded = safe_read_file(
            package_path, "review package", config.file_ops, config.logger,
            critical=True, as_text=False,
        )
        package = parse_review_package(loaded)
        store = ProgressStore.open_existing(layout.root, config.file_ops, config.logger)
        try:
            leaves = store.read_work()
            edits = classify_edits(package, index_leaves(leaves))
            context = ReviewValidationContext(
                config, WorkInputs(target, layout, leaves, config.file_ops, config.logger),
                factories, glossaries, contexts, default_options, bootstrap_llm, target.is_manifest,
            )
            _validate_edits(context, edits)
            plan = build_apply_plan(edits, leaves)
            store.apply_review(plan)
            applied = len(edits)
        finally:
            store.close()
    config.logger.info(f"Imported {applied} review edit(s) from {package_path}")
