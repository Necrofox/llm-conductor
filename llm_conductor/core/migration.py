"""Read-only proof of the released request identities and their replacements."""
from __future__ import annotations

import copy
import json
import os
import time
from dataclasses import asdict, replace
from types import SimpleNamespace
from typing import Any, Callable, Mapping, Sequence

from llm_conductor.constants import (
    CACHE_KEY_VERSION,
    INPUT_FROZEN_DRAFT,
    MIGRATION_FUTURE_INPUT_UNAVAILABLE,
    MIGRATION_PROOF_ACCEPTED,
    MIGRATION_PROOF_DIFFERENT,
    MIGRATION_PROOF_IDENTICAL,
    MIGRATION_PROOF_NOT_CHECKED,
    MIGRATION_PROOF_SELECTED,
    MIGRATION_STRICT_BRANCH,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    PROGRESS_DB_FILENAME,
    RUN_STAGE_ALL,
    RUN_STAGE_TRANSLATE,
    RUN_STAGE_VERIFY,
    STAGE_REDACTED,
    STAGE_TRANSLATED,
)
from llm_conductor.core.api_client import build_model_payload
from llm_conductor.core.cache import build_sampling_identity
from llm_conductor.core.io import safe_read_file
from llm_conductor.core.migration_guard import require_no_migration
from llm_conductor.core.migration_proof import RequestProofCounter, RequestProofError
from llm_conductor.core.migration_types import (
    CacheMigration,
    DatabaseMigration,
    MigratedLeaf,
    MigrationFile,
    MigrationProfile,
    MigrationWork,
    StateMigrationPlan,
    StateMigrationSelection,
    thaw,
)
from llm_conductor.core.progress_types import (
    CacheWriteObligation,
    FileStageHeader,
    ImportJournal,
    LeafUpdate,
    ReviewSnapshot,
    StoredLeaf,
    WorkLeaf,
)
from llm_conductor.core.resume import (
    leaf_input_digest,
    source_fingerprint,
    stage_resume_identity,
)
from llm_conductor.core.review import canonical_imported_answers
from llm_conductor.exceptions import FileOperationError, ProgressError
from llm_conductor.interfaces import FileOperationsProtocol, Logger
from llm_conductor.l10n.context import KeyPath, LinguisticContext
from llm_conductor.l10n.request import LeafRequest, assemble_leaf_request
from llm_conductor.source_contracts.cache import cache_filename as source_cache_filename
from llm_conductor.source_contracts.cache import (
    owns_review_cache_entry,
    provable_cache_text,
)
from llm_conductor.source_contracts.constants_114 import (
    CACHE_KEY_VERSION as LEGACY_MIGRATION_KEY_VERSION,
)
from llm_conductor.source_contracts.constants_114 import (
    CACHE_REVIEW_OPERATION as SOURCE_CACHE_REVIEW_OPERATION,
)
from llm_conductor.source_contracts.content import ContentRules as SourceContentRules
from llm_conductor.source_contracts.context import ContextRule as SourceContextRule
from llm_conductor.source_contracts.context import KeyPath as SourceKeyPath
from llm_conductor.source_contracts.context import (
    LinguisticContext as SourceLinguisticContext,
)
from llm_conductor.source_contracts.identity import SourceRequestIdentity
from llm_conductor.source_contracts.identity import (
    leaf_input_digest as source_leaf_input_digest,
)
from llm_conductor.source_contracts.provider import (
    build_model_payload as build_source_payload,
)
from llm_conductor.source_contracts.request import LeafRequest as SourceLeafRequest
from llm_conductor.source_contracts.request import (
    assemble_leaf_request as assemble_source_request,
)
from llm_conductor.source_contracts.sampling import (
    build_sampling_identity as build_source_sampling_identity,
)
from llm_conductor.source_contracts.state import read_progress as read_source_progress


def _migration_snapshot(root: str, file_ops: FileOperationsProtocol) -> ReviewSnapshot:
    """Adapt the frozen v2 reader's records to the current migration plan."""
    snapshot = read_source_progress(root, file_ops)
    journal = snapshot.journal
    converted_journal = None if journal is None else ImportJournal(
        operation_id=journal.operation_id, keys=journal.keys, points=journal.points,
        before=tuple(WorkLeaf(**asdict(row)) for row in journal.before),
        expected=tuple(WorkLeaf(**asdict(row)) for row in journal.expected),
        generations=journal.generations, stale=journal.stale,
        cache_answers=tuple(LeafUpdate(**asdict(row)) for row in journal.cache_answers),
        headers={key: FileStageHeader(**asdict(value)) if value is not None else None
                 for key, value in journal.headers.items()},
    )
    return ReviewSnapshot(
        leaves=tuple(WorkLeaf(**asdict(row)) for row in snapshot.leaves),
        headers={key: FileStageHeader(**asdict(value)) for key, value in snapshot.headers.items()},
        generations=snapshot.generations,
        journal=converted_journal,
        stale=snapshot.stale,
        cache_writes=tuple(CacheWriteObligation(**asdict(row)) for row in snapshot.cache_writes),
    )


def legacy_key(runtime: Mapping[str, Any], request: LeafRequest | SourceLeafRequest, value: str,
               operation: str, mode: str, path: KeyPath) -> str:
    """Serialize the pinned v5 full key without changing runtime globals."""
    return SourceRequestIdentity(mode).create_cache_key(
        operation, runtime['model'], runtime['system_prompt'], request.request_prompt, value,
        build_source_sampling_identity(runtime), api_url=runtime.get('api_url', ''),
        allowed_scripts=request.allowed_scripts, content_identity=runtime['processing'].identity,
        resource_key=str(SourceKeyPath(path.segments)) if 'resource_key' in request.fingerprints else None)


def legacy_run_fingerprint(runtime: Mapping[str, Any], source: Any,
                           operation: str, mode: str) -> str:
    """Return the complete released file/stage identity."""
    return SourceRequestIdentity(mode).stage(runtime, source, operation)[1]


def _request(file: MigrationFile, profile: MigrationProfile, runtime: Mapping[str, Any],
             value: str, original: str | None, path: KeyPath, operation: str) -> LeafRequest | SourceLeafRequest:
    if runtime is profile.old[operation]:
        mode = None if file.is_current else (
            profile.branch if operation == OPERATION_TRANSLATION else OPERATION_VERIFICATION)
        config = SimpleNamespace(
            logger=profile.config.logger, is_debug_mode=profile.config.is_debug_mode,
            glossary_patterns_cache=profile.source_glossary_cache,
            validation=SimpleNamespace(allowed_scripts=runtime['allowed_scripts']))
        # Older programmatic callers may supply already compiled rules. The
        # CLI supplies a separately decoded source catalog from its raw TOML.
        context = file.source_context
        if context is None:
            context = tuple(SourceContextRule(
                rule.name, rule.match, rule.pattern, rule.slot, rule.priority, rule.text,
                SourceKeyPath(rule.exact_path.segments) if rule.exact_path is not None else None)
                for rule in file.context)
        return assemble_source_request(
            value=value, path=SourceKeyPath(path.segments), is_verification=operation == OPERATION_VERIFICATION,
            original_data=original, glossary=file.glossary, runtime_config=runtime,
            rules=SourceContentRules(*runtime['processing'].identity),
            context_analyzer=SourceLinguisticContext(config, context),
            cache_manager=SourceRequestIdentity(mode), config=config)
    return assemble_leaf_request(
        value=value, path=path, is_verification=operation == OPERATION_VERIFICATION, original_data=original,
        glossary=file.glossary, runtime_config=runtime, rules=runtime['processing'],
        context_analyzer=LinguisticContext(profile.config, file.context),
        cache_manager=profile.config.cache_manager, config=profile.config,
    )


def _proof(file: MigrationFile, profile: MigrationProfile, operation: str,
           value: str, original: str | None, segments: list[Any]) -> tuple[str, LeafRequest]:
    old, new = profile.old[operation], profile.new[operation]
    path = KeyPath(tuple(segments))
    before = _request(file, profile, old, value, original, path, operation)
    after = _request(file, profile, new, value, original, path, operation)
    old_wire = build_source_payload(before.masked_text, dict(old, prompt=before.request_prompt))
    new_wire = build_model_payload(after.masked_text, dict(new, prompt=after.request_prompt))
    fields = ('api_url', 'api_type', 'api_key', 'allowed_scripts')
    differences = [key for key in fields if old.get(key) != new.get(key)]
    if old_wire != new_wire:
        differences.extend(f'provider_payload.{key}' for key in ('model', 'messages', 'stream')
                           if old_wire.get(key) != new_wire.get(key))
        old_sampling = {key: value for key, value in old_wire.items() if key not in ('model', 'messages', 'stream')}
        new_sampling = {key: value for key, value in new_wire.items() if key not in ('model', 'messages', 'stream')}
        if old_sampling != new_sampling:
            differences.append('provider_payload.sampling')
    if old['processing'].identity != new['processing'].identity:
        differences.append('processing')
    if (before.prefix, before.suffix, before.tag_map) != (after.prefix, after.suffix, after.tag_map):
        differences.append('masking_or_boundary_whitespace')
    if differences:
        raise RequestProofError(tuple(differences))
    if before.cache_key is None or not isinstance(after, LeafRequest):
        raise ProgressError('unavailable: request identity')
    return before.cache_key, after


def _checked_proof(counter: RequestProofCounter, root: str, file: MigrationFile,
                   profile: MigrationProfile, operation: str, value: str, original: str | None,
                   segments: list[Any], scope: str | None) -> tuple[str, LeafRequest]:
    """Use the shared proof and optionally record its value-free coverage."""
    try:
        result = _proof(file, profile, operation, value, original, segments)
    except RequestProofError as exc:
        if scope is not None:
            counter.record(root, file.relative_path, profile.branch, operation, scope,
                           MIGRATION_PROOF_DIFFERENT, differences=exc.differences)
        raise
    if scope is not None:
        counter.record(root, file.relative_path, profile.branch, operation, scope, MIGRATION_PROOF_IDENTICAL)
    return result


def _walk(tree: Any, path: tuple[Any, ...] = ()):
    if isinstance(tree, str):
        yield list(path), tree
    elif isinstance(tree, dict):
        for key, item in tree.items():
            yield from _walk(item, (*path, key))
    elif isinstance(tree, list):
        for index, item in enumerate(tree):
            yield from _walk(item, (*path, index))


_LeafIndex = Mapping[tuple[str, str, str], WorkLeaf]
_StageIndex = Mapping[tuple[str, str], Sequence[WorkLeaf]]
_Collisions = dict[str, dict[str, set[str]]]
_CacheMapper = Callable[[str, str, LeafRequest], str | None]


def _index_leaves(leaves: Sequence[WorkLeaf]) -> tuple[dict[tuple[str, str, str], WorkLeaf],
                                                     dict[tuple[str, str], list[WorkLeaf]]]:
    """Index one snapshot once for leaf lookup and stage-local iteration."""
    accepted = {}
    stages: dict[tuple[str, str], list[WorkLeaf]] = {}
    for row in leaves:
        accepted[row.relative_path, row.stage, row.leaf_path] = row
        stages.setdefault((row.relative_path, row.stage), []).append(row)
    return accepted, stages


def _stage_operation(header: FileStageHeader) -> str:
    """Require a supported stage and its matching stored operation."""
    if header.stage not in (STAGE_TRANSLATED, STAGE_REDACTED):
        raise ProgressError('unavailable: unsupported accepted stage')
    operation = OPERATION_TRANSLATION if header.stage == STAGE_TRANSLATED else OPERATION_VERIFICATION
    if header.operation != operation:
        raise ProgressError('incompatible: stored stage operation')
    return operation


def _record_answer(collisions: _Collisions, new_key: str, old_key: str, answer: str) -> None:
    """Reject different answers from distinct source keys sharing a target key."""
    group = collisions.setdefault(new_key, {})
    group.setdefault(old_key, set()).add(answer)
    if len(group) > 1 and len(set().union(*group.values())) > 1:
        raise ProgressError('conflict: distinct accepted answers collapse to one key')


def _frozen_string_at(tree: Any, segments: Sequence[Any]) -> str | None:
    """Read a frozen leaf without copying the complete source or draft per row."""
    node = tree
    for segment in segments:
        if isinstance(node, Mapping) and isinstance(segment, str) and segment in node:
            node = node[segment]
            continue
        if isinstance(node, tuple) and type(segment) is int and 0 <= segment < len(node):
            node = node[segment]
            continue
        return None
    return node if isinstance(node, str) else None


def _accepted_input(file: MigrationFile, row: WorkLeaf, accepted: _LeafIndex,
                    imports: Mapping[str, str]) -> tuple[list[Any], str, str]:
    """Recover a stored row's exact input, retaining frozen-draft provenance."""
    segments = json.loads(row.leaf_path)
    if not isinstance(segments, list) or any(type(part) not in (str, int) for part in segments):
        raise ProgressError('unavailable: malformed accepted leaf path')
    original = _frozen_string_at(file.source, segments)
    value = original
    if row.stage == STAGE_REDACTED:
        if row.input_kind == INPUT_FROZEN_DRAFT:
            value = _frozen_string_at(file.draft, segments)
        elif file.draft is not None:
            raise ProgressError('incompatible: verification input provenance changed')
        else:
            translation = accepted.get((row.relative_path, STAGE_TRANSLATED, row.leaf_path))
            value = (imports.get(translation.cache_key, translation.value) if translation
                     else _frozen_string_at(file.translated, segments))
    if value is None or original is None:
        raise ProgressError('unavailable: accepted request input is missing')
    if row.input_digest is not None and row.input_digest != source_leaf_input_digest(value):
        raise ProgressError('incompatible: accepted input dependency changed')
    return segments, original, value


def _verification_cache_input(file: MigrationFile, segments: list[Any], old_key: str,
                              translation: WorkLeaf | None, imports: Mapping[str, str],
                              cached: str | None) -> str | None:
    """Select a draft or an answer proved for this branch's full translation key.

    Empty answers remain usable. A row from another branch cannot replace
    this branch's canonical import or cached translation.
    """
    if file.draft is not None:
        return _frozen_string_at(file.draft, segments)
    if translation is not None and translation.cache_key == old_key:
        return imports.get(old_key, translation.value)
    return imports.get(old_key, cached)


def _validate_current_file(file: MigrationFile, snapshot: ReviewSnapshot, stages: _StageIndex,
                           accepted: _LeafIndex, imports: Mapping[str, str],
                           collisions: _Collisions) -> None:
    """Validate current identities and seed collisions without planning SQL writes."""
    profile = file.profiles[0]
    for stage in (STAGE_TRANSLATED, STAGE_REDACTED):
        header = snapshot.headers.get((file.relative_path, stage))
        if header is None:
            continue
        operation = _stage_operation(header)
        runtime = profile.old[operation]
        _, fingerprint, _ = SourceRequestIdentity().stage(runtime, thaw(file.source), operation)
        if fingerprint != header.run_fingerprint:
            raise ProgressError('incompatible: current profile does not match stored accepted state')
        for row in stages.get((file.relative_path, stage), ()):
            segments, original, value = _accepted_input(file, row, accepted, imports)
            request = _request(file, profile, runtime, value,
                               original if operation == OPERATION_VERIFICATION else None, KeyPath(tuple(segments)), operation)
            if request.cache_key != row.cache_key:
                raise ProgressError('incompatible: current accepted leaf key')
            _record_answer(collisions, row.cache_key, row.cache_key, imports.get(row.cache_key, row.value))


def _migrate_stage(file: MigrationFile, header: FileStageHeader, rows: Sequence[WorkLeaf],
                   accepted: _LeafIndex, imports: Mapping[str, str], collisions: _Collisions,
                   map_cache: _CacheMapper, warnings: list[str], root: str, counter: RequestProofCounter,
                   ) -> tuple[FileStageHeader, tuple[MigratedLeaf, ...]]:
    """Prove and convert one legacy stage while retaining accepted row contents."""
    operation = _stage_operation(header)
    source = thaw(file.source)
    matches = [profile for profile in file.profiles if legacy_run_fingerprint(
        profile.old[operation], source, operation,
        profile.branch if operation == OPERATION_TRANSLATION else OPERATION_VERIFICATION) == header.run_fingerprint]
    if not matches:
        raise ProgressError('incompatible: source or effective profile does not match stored identity')
    profile = matches[0]
    if file.selected_branch is not None:
        selected = next((item for item in file.profiles if item.branch == file.selected_branch), None)
        if selected is None:
            raise ProgressError('unavailable: selected target profile binding')
        profile = MigrationProfile(profile.branch, profile.old, selected.new, selected.config)
    elif operation == OPERATION_TRANSLATION and profile.branch == MIGRATION_STRICT_BRANCH:
        warnings.append(f'Standalone strict progress: select the reported strict --llm-config '
                        f'profile when continuing {root} / {file.relative_path}')
    runtime = profile.new[operation]
    target_id = stage_resume_identity(
        operation_type=operation, model=runtime['model'], system_prompt=runtime['system_prompt'],
        prompt_template=runtime['prompt'], sampling_identity=build_sampling_identity(runtime),
        api_url=runtime['api_url'], allowed_scripts=tuple(runtime['allowed_scripts']),
        content_identity=runtime['processing'].identity, source_digest=source_fingerprint(source))
    target_header = replace(header, run_fingerprint=target_id.run_fingerprint,
                            source_digest=target_id.source_digest, components_json=target_id.components_json)
    changes = []
    for row in rows:
        segments, original, value = _accepted_input(file, row, accepted, imports)
        old_key, request = _checked_proof(counter, root, file, profile, operation, value,
            original if operation == OPERATION_VERIFICATION else None, segments, MIGRATION_PROOF_ACCEPTED)
        if old_key != row.cache_key:
            raise ProgressError('incompatible: stored full leaf key does not match source request')
        new_key = request.cache_key
        if new_key is None:
            raise ProgressError('unavailable: target leaf key')
        _record_answer(collisions, new_key, old_key, imports.get(old_key, row.value))
        before = StoredLeaf(row.cache_key, row.value, row.revision, row.origin,
                            row.input_digest, row.fingerprints_json, row.input_kind)
        changes.append(MigratedLeaf(row.relative_path, row.stage, row.leaf_path, before,
            replace(before, cache_key=new_key, input_digest=leaf_input_digest(value),
                    fingerprints_json=json.dumps(request.fingerprints, sort_keys=True))))
        map_cache(operation, old_key, request)
    return target_header, tuple(changes)


def _scan_requests(work: MigrationWork, file: MigrationFile, accepted: _LeafIndex,
                   imports: Mapping[str, str], map_cache: _CacheMapper,
                   counter: RequestProofCounter) -> None:
    """Prove selected requests and reconstruct cache inputs in the same leaf walk."""
    source = thaw(file.source)
    for profile in file.profiles:
        selected = file.selected_branch is None or file.selected_branch == profile.branch
        translates = selected and file.stage in (RUN_STAGE_ALL, RUN_STAGE_TRANSLATE)
        verifies = selected and file.stage in (RUN_STAGE_ALL, RUN_STAGE_VERIFY)
        rules = SourceContentRules(*profile.old[OPERATION_TRANSLATION]['processing'].identity)
        for segments, original in _walk(source):
            eligible = rules.accepts(original)
            old_key = None
            cached = None
            if eligible:
                old_key, request = _checked_proof(counter, work.root, file, profile, OPERATION_TRANSLATION,
                    original, None, segments, MIGRATION_PROOF_SELECTED if translates else None)
                if file.is_current:
                    old_key = request.cache_key
                else:
                    cached = map_cache(OPERATION_TRANSLATION, old_key, request)
            leaf_path = KeyPath(tuple(segments)).report_key()
            translation = accepted.get((file.relative_path, STAGE_TRANSLATED, leaf_path))
            value = (_verification_cache_input(file, segments, old_key, translation, imports, cached)
                     if old_key is not None else _frozen_string_at(file.draft, segments))
            if value is None and file.stage == RUN_STAGE_VERIFY and file.draft is None:
                value = _frozen_string_at(file.translated, segments)
            if value is None:
                if verifies and eligible:
                    counter.record(work.root, file.relative_path, profile.branch, OPERATION_VERIFICATION,
                        MIGRATION_PROOF_SELECTED, MIGRATION_PROOF_NOT_CHECKED, reason=MIGRATION_FUTURE_INPUT_UNAVAILABLE)
                continue
            if SourceContentRules(*profile.old[OPERATION_VERIFICATION]['processing'].identity).accepts(value):
                old_key, request = _checked_proof(counter, work.root, file, profile, OPERATION_VERIFICATION,
                    value, original, segments, MIGRATION_PROOF_SELECTED if verifies else None)
                if not file.is_current:
                    map_cache(OPERATION_VERIFICATION, old_key, request)


def plan_state_migration(selection: StateMigrationSelection, file_ops: FileOperationsProtocol,
                         logger: Logger, *, now: float | None = None) -> StateMigrationPlan:
    """Prove all selected accepted rows and reconstructible cache entries.

    Args:
        selection: Complete works with pinned source and target settings.
        file_ops: Read-only IO used for snapshots and cache documents.
        logger: Read diagnostics.
        now: Fixed expiry clock for reproducible offline checks.

    Returns:
        A plan whose issues prohibit every write in the selected operation.
    """
    now = time.time() if now is None else now
    databases = []
    issues: list[str] = []
    warnings: list[str] = []
    counter = RequestProofCounter()
    cache_documents: dict[str, dict[str, Any]] = {}
    cache_targets: dict[tuple[str, str], tuple[str, str]] = {}
    converted: dict[str, set[str]] = {}
    dirty_caches: set[str] = set()
    seen_roots: set[str] = set()
    snapshots = {}
    snapshot_errors = {}
    for selected_work in selection.works:
        root = os.path.normcase(os.path.realpath(selected_work.root))
        if root in snapshots or root in snapshot_errors:
            continue
        try:
            require_no_migration(os.path.join(selected_work.root, PROGRESS_DB_FILENAME))
            if selected_work.cache_dir is not None:
                for operation in (OPERATION_TRANSLATION, OPERATION_VERIFICATION):
                    require_no_migration(os.path.join(selected_work.cache_dir,
                        source_cache_filename(operation)))
            snapshots[root] = _migration_snapshot(selected_work.root, file_ops)
        except (ProgressError, FileOperationError) as exc:
            snapshot_errors[root] = str(exc)
    for work in selection.works:
        root = os.path.normcase(os.path.realpath(work.root))
        if root in seen_roots:
            issues.append(f'conflict: duplicate work selection: {work.root}')
            continue
        seen_roots.add(root)
        where = work.root
        try:
            if root in snapshot_errors:
                raise ProgressError(snapshot_errors[root])
            snapshot = snapshots[root]
            imports = canonical_imported_answers(snapshot.leaves)
            files = {item.relative_path: item for item in work.files}
            if len(files) != len(work.files):
                raise ProgressError('conflict: duplicate file bindings')
            headers: list[FileStageHeader] = []
            changes: list[MigratedLeaf] = []
            accepted, stages = _index_leaves(snapshot.leaves)
            collisions: _Collisions = {}
            for header in snapshot.headers.values():
                if header.relative_path not in files:
                    raise ProgressError('unavailable: accepted file has no selected source/profile binding')
                _stage_operation(header)
            for file in work.files:
                if not file.profiles:
                    raise ProgressError('unavailable: accepted file has no profile binding')
                if file.is_current:
                    _validate_current_file(file, snapshot, stages, accepted, imports, collisions)
            legacy_files = tuple(file for file in work.files if not file.is_current)
            for file in work.files:
                if file.is_current:
                    _scan_requests(work, file, accepted, imports, lambda *_: None, counter)
            if not legacy_files:
                continue
            documents: dict[str, dict[str, Any]] = {}
            if work.cache_dir is not None:
                for operation in (OPERATION_TRANSLATION, OPERATION_VERIFICATION):
                    path = os.path.join(work.cache_dir, source_cache_filename(operation))
                    where = path
                    if path not in cache_documents:
                        document = (safe_read_file(path, 'migration cache', file_ops, logger,
                                                  critical=True, as_text=False)
                                    if os.path.isfile(path) else {})
                        if not isinstance(document, dict):
                            raise ProgressError('unavailable: invalid cache document')
                        cache_documents[path] = copy.deepcopy(document)
                    documents[operation] = cache_documents[path]
                for obligation in (row for selected_snapshot in snapshots.values()
                                   for row in selected_snapshot.cache_writes):
                    if os.path.normcase(os.path.realpath(obligation.directory)) != os.path.normcase(
                            os.path.realpath(work.cache_dir)):
                        continue
                    document = documents.get(obligation.operation, {})
                    entry = document.get(obligation.cache_key)
                    owned = owns_review_cache_entry(entry, obligation.operation_id, confirmed=obligation.confirmed)
                    if obligation.revoked and owned:
                        document.pop(obligation.cache_key, None)
                        dirty_caches.add(os.path.join(work.cache_dir, source_cache_filename(obligation.operation)))
            else:
                warnings.append(f'cache not checked (disabled): {work.root}')

            def map_cache(operation: str, old_key: str, request: LeafRequest,
                          work=work, documents=documents, imports=imports) -> str | None:
                if work.cache_dir is None:
                    return None
                path = os.path.join(work.cache_dir, source_cache_filename(operation))
                document = documents[operation]
                entry = document.get(old_key)
                text = provable_cache_text(entry, LEGACY_MIGRATION_KEY_VERSION, now, work.cache_expiry_days)
                if text is None:
                    return None
                text = imports.get(old_key, text)
                new_key = request.cache_key
                if new_key is None:
                    raise ProgressError('unavailable: target request identity')
                prior = cache_targets.get((path, new_key))
                if prior is not None and prior != (old_key, text) and prior[1] != text:
                    raise ProgressError('conflict: distinct cache answers collapse to one key')
                existing = document.get(new_key)
                if isinstance(existing, dict) and existing.get('value') != text:
                    raise ProgressError('conflict: destination cache answer differs')
                target: dict[str, Any] = dict(
                    entry if isinstance(entry, dict) else {}, value=text, cache_key_version=CACHE_KEY_VERSION,
                    fingerprints=request.fingerprints)
                target.pop(SOURCE_CACHE_REVIEW_OPERATION, None)
                if isinstance(existing, dict):
                    target['timestamp'] = min(target['timestamp'], existing['timestamp'])
                document[new_key] = target
                cache_targets[path, new_key] = old_key, text
                converted.setdefault(path, set()).add(old_key)
                return text

            for identity, header in snapshot.headers.items():
                file = files[header.relative_path]
                if file.is_current:
                    continue
                where = f'{work.root} / {header.relative_path} ({header.stage})'
                target_header, leaves = _migrate_stage(
                    file, header, stages.get(identity, ()), accepted, imports, collisions,
                    map_cache, warnings, work.root, counter)
                headers.append(target_header)
                changes.extend(leaves)
            # Enumerate selected source requests too: cache-only work has no accepted rows.
            for file in legacy_files:
                where = f'{work.root} / {file.relative_path}'
                _scan_requests(work, file, accepted, imports, map_cache, counter)
            if headers:
                databases.append(DatabaseMigration(work.root, tuple(headers), tuple(changes),
                                                   snapshot.journal is not None))
            if headers and snapshot.journal is not None:
                warnings.append(f'Last-import undo will reset; original snapshot retained: {work.root}')
        except (ProgressError, FileOperationError, ValueError, TypeError, KeyError) as exc:
            # Only fixed domain reasons are safe to display; parser values may contain user content.
            reason = str(exc) if isinstance(exc, ProgressError) else 'unavailable: state or request metadata'
            issues.append(f'{where}: {reason}')
    caches = tuple(CacheMigration(path, json.dumps(document, ensure_ascii=False), len(converted.get(path, ())),
                                  sum((not isinstance(entry, dict) or entry.get('cache_key_version') != CACHE_KEY_VERSION)
                                      and key not in converted.get(path, ())
                                      for key, entry in document.items()),
                                  bool(converted.get(path) or path in dirty_caches))
                   for path, document in cache_documents.items() if document or path in dirty_caches)
    warnings.extend(f'{cache.path}: {cache.unavailable} cache entry/entries not carried '
                    '(expired, unsupported, or no proved selected request); original entries are retained'
                    for cache in caches if cache.unavailable)
    return StateMigrationPlan(selection, tuple(databases), caches, tuple(issues), tuple(warnings), counter.summaries())
