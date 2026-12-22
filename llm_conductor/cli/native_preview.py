"""Read-only native request preview over a completely checked job snapshot."""
from __future__ import annotations

import uuid
from typing import Any

from llm_conductor.cli.native_jobs import PreparedJob
from llm_conductor.constants import STAGE_REFINE
from llm_conductor.exceptions import FileOperationError, TargetError
from llm_conductor.interfaces import (
    FileOperationsProtocol,
    Logger,
    NativeRequestKeyProtocol,
)
from llm_conductor.l10n.native_preview import (
    format_native_preview,
    native_preview_record,
)
from llm_conductor.l10n.native_request import prepare_native_request, string_leaves
from llm_conductor.l10n.preview import PreviewSelection


def _at_path(document: Any, path: tuple[str | int, ...]) -> Any:
    for segment in path:
        document = document[segment]
    return document


def preview_native_job(prepared: PreparedJob, selection: PreviewSelection, file_ops: FileOperationsProtocol,
                       logger: Logger, identity: NativeRequestKeyProtocol | None = None) -> tuple[str, ...]:
    """Prepare explicit preview sink output without model calls or accepted-state writes."""
    run_id = uuid.uuid4().hex
    displayed = []
    max_depth = prepared.job.conductor.settings['limits']['max_recursion_depth']
    for item in prepared.entries:
        original = item.original
        draft = item.draft
        for stage in item.entry.selected_stages:
            template = item.prompts[stage]
            refine = stage == STAGE_REFINE
            preliminary = refine and item.entry.draft_path is None
            if preliminary and item.entry.stage == STAGE_REFINE:
                raise TargetError('Refine requires compatible accepted transform work or a frozen draft.')
            current = draft if refine and item.entry.draft_path is not None else original
            for path, value in string_leaves(current, max_depth=max_depth):
                if not item.profile.content.accepts(value) or not selection.reserve(path.report_key()):
                    continue
                prefix = None
                if template.uses_prefix and prepared.prefix_catalog is not None:
                    prefix = prepared.prefix_catalog.lookup(item.entry.relative_path, stage, path.segments)
                request = prepare_native_request(
                    stage=item.profile.stages[stage], template=template, relative_path=item.entry.relative_path,
                    path=path, value=value, original=_at_path(original, path.segments),
                    context=item.context_selector, glossary=item.glossary_selector,
                    rules=item.profile.content, request_prefix=prefix,
                )
                if request is None:
                    continue
                if selection.stdout:
                    displayed.append(format_native_preview(request, preliminary=preliminary))
                if selection.output_path is not None:
                    key = None if preliminary or identity is None else identity(request)
                    selection.add(native_preview_record(request, run_id, preliminary=preliminary, request_key=key))
    prepared.recheck(file_ops, logger)
    if selection.output_path is not None:
        job = prepared.job

        def check_destination(path: str) -> None:
            job.layout.check_external_file(path, job.protected_inputs,
                                           (entry.relative_path for entry in job.entries), log_dir=job.conductor.log_dir,
                                           include_cache=job.conductor.cache_enabled, flag='--preview-output')

        try:
            file_ops.write_guarded_text_atomic(selection.output_path, selection.jsonl_text(), check_destination,
                                               before_commit=lambda: prepared.recheck(file_ops, logger))
        except OSError as error:
            raise FileOperationError(f'Cannot write request preview {selection.output_path}: {error}') from error
    return tuple(displayed)
