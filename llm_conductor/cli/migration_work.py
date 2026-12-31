"""Read-only handoff between configuration conversion and accepted-work verification."""
from __future__ import annotations

import hashlib
import os
import tomllib
from dataclasses import replace

from llm_conductor.cli.migration_history import resolve_job_sources
from llm_conductor.cli.migration_jobs import PlannedJob, selected_profile
from llm_conductor.cli.migration_plan import capture_file, verified_snapshot
from llm_conductor.cli.native_jobs import (
    JobOptions,
    NativeJobResolver,
    ResolvedJob,
)
from llm_conductor.cli.paths import is_inside
from llm_conductor.constants import (
    CACHE_FILENAME_TEMPLATE,
    LEAVES_DIR_NAME,
    MIGRATION_DIRECTORY,
    MIGRATION_STRICT_BRANCH,
    MIGRATION_STYLE_BRANCH,
    NATIVE_STAGES,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    REQUEST_PREFIXES_FILENAME,
    RESULT_OWNER_FILENAME,
)
from llm_conductor.core.environment import EnvironmentSnapshot
from llm_conductor.core.migration_sources import SourceHistory
from llm_conductor.core.native_migration_types import (
    FileProof,
    PlannedFile,
    ProfileProjection,
    VerifiedMigrationPlan,
)
from llm_conductor.core.request_prefixes import (
    PrefixAddress,
    parse_prefix_catalog,
)
from llm_conductor.exceptions import ConfigValidationError, ProgressError, TargetError
from llm_conductor.interfaces import FileOperationsProtocol, Logger
from llm_conductor.l10n.native_prompt import compile_prompt
from llm_conductor.migration_exchange import (
    PreparedProfile,
    RefusalReason,
    WorkEffects,
    WorkEntry,
    WorkJob,
    WorkRefusal,
    prepared_profile_path,
)
from llm_conductor.native_config import NativeProfile
from llm_conductor.schema import MANIFEST_SCHEMA
from llm_conductor.source_contracts.manifest_114 import ResolvedTarget as LegacyTarget
from llm_conductor.toml_render import serialize_document

__all__ = [
    'PreparedProfile', 'RefusalReason', 'WorkEffects', 'WorkEntry', 'WorkJob', 'WorkRefusal',
    'bind_work', 'combine_configuration', 'combine_work', 'prepared_profile_path',
]


def bind_work(selected: PlannedJob, io: FileOperationsProtocol, logger: Logger, env: EnvironmentSnapshot) -> WorkJob:
    """Bind the original document of each entry before handing off a job."""
    plan, job = selected.configuration, selected.job
    files = {os.path.normcase(item.target.path): item for item in plan.files}
    config = files[os.path.normcase(job.conductor_path)]
    version = config.source_version
    if version is None and (selected.requested_version or selected.source or
                            SourceHistory(plan.base, io).has_binding('conductor', job.conductor_path)):
        history = resolve_job_sources(selected, io, logger, environ=env)
        pending = {item.target.path: item.pending_prompts for item in history.selection.configuration.files}
        entries = tuple(WorkEntry(old.original, target, old.branch, old.model.data,
                                  old.context.data if old.context else old.fresh_context, old.active, paths,
                                  pending[target.profile_path])
                        for old, target, paths in zip(history.entries, job.entries, selected.leaf_paths, strict=True))
        return WorkJob(history.selection, history.conductor.version, history.conductor.data, entries)

    documents: dict[str, bytes] = {}
    profiles: dict[str, NativeProfile] = {}

    def read(path: str) -> bytes:
        key = os.path.normcase(path)
        if key not in documents:
            documents[key] = verified_snapshot(files[key].target, io).data
        return documents[key]

    bound = []
    for index, target in enumerate(job.entries):
        key = os.path.normcase(target.profile_path)
        if key not in profiles:
            profiles[key] = selected_profile(files[key], io, env)
        if version is None:
            bound.append(WorkEntry(target, target, None, None, None, profiles[key], selected.leaf_paths[index]))
            continue
        original = selected.source_entries[index]
        row = selected.source.targets[index] if selected.source else None
        branch = MIGRATION_STRICT_BRANCH if isinstance(row, LegacyTarget) and row.strict else MIGRATION_STYLE_BRANCH
        bound.append(WorkEntry(original, target, branch, read(original.profile_path),
                               read(original.context_path) if original.context_path else None, profiles[key],
                               selected.leaf_paths[index], files[key].pending_prompts))
    return WorkJob(selected, version, read(job.conductor_path) if version else None, tuple(bound))


def combine_configuration(jobs: tuple[WorkJob, ...]) -> VerifiedMigrationPlan:
    """Coalesce identical effects and guard every work layout against the whole batch."""
    base = jobs[0].selection.configuration.base
    files: dict[str, PlannedFile] = {}
    inputs: dict[str, FileProof] = {}
    locks: dict[str, None] = {}
    notices: dict[str, None] = {}
    work: set[str] = set()
    caches: set[str] = set()
    for request in jobs:
        plan, job = request.selection.configuration, request.selection.job
        layout = job.layout
        if any(is_inside(layout.work_dir, other) or is_inside(other, layout.work_dir) for other in work):
            raise TargetError(f'Conflicting work directories: {layout.work_dir}')
        work.add(layout.work_dir)
        if job.conductor.cache_enabled:
            caches.add(layout.cache_dir)
        locks.update(dict.fromkeys(layout.lock_paths(include_cache=job.conductor.cache_enabled)))
        notices.update(dict.fromkeys(plan.notices))
        for item in plan.files:
            key = os.path.normcase(item.target.path)
            if files.setdefault(key, item) != item:
                raise ProgressError(f'Conflicting migration destinations: {item.target.path}')
        for proof in plan.inputs:
            if inputs.setdefault(os.path.normcase(proof.path), proof) != proof:
                raise ProgressError(f'Conflicting input snapshots: {proof.path}')

    archive = os.path.join(base, MIGRATION_DIRECTORY)
    for root in work | caches:
        if is_inside(root, archive) or is_inside(archive, root):
            raise TargetError(f'Output overlaps the migration archive: {root}')
    for root in work:
        if any(is_inside(root, cache) or is_inside(cache, root) for cache in caches):
            raise TargetError(f'Work and cache directories overlap: {root}')
    protected = {p.path for p in inputs.values()} | {item.target.path for item in files.values()}
    for request in jobs:
        protected.update(request.selection.job.protected_inputs)
    for request in jobs:
        job = request.selection.job
        job.layout.check_paths(protected, (e.relative_path for e in job.entries), include_cache=job.conductor.cache_enabled)
    return VerifiedMigrationPlan(base, tuple(files.values()), tuple(locks), tuple(inputs.values()), notices=tuple(notices))


def _redirect_manifest(job: ResolvedJob, files: dict[str, PlannedFile], redirects: dict[str, str],
                       io: FileOperationsProtocol) -> None:
    key = os.path.normcase(job.path)
    item = files[key]
    payload = item.payload or verified_snapshot(item.target, io).data
    document = tomllib.loads(payload.decode('utf-8-sig'))
    expected = []
    for row, entry in zip(document['jobs'], job.entries, strict=True):
        selected = redirects.get(os.path.normcase(entry.profile_path))
        if selected:
            row['profile'] = os.path.basename(selected)
        expected.append(replace(entry, profile_path=selected) if selected else entry)
    data, parsed = serialize_document(document)
    checked = NativeJobResolver.resolve_selection(
        job.path, job.conductor_path, job.conductor, JobOptions(no_cache=not job.conductor.cache_enabled),
        MANIFEST_SCHEMA.resolve_document(parsed, job.path), dict(job.default_selection))
    if checked.entries != tuple(expected) or checked.layout != job.layout:
        raise TargetError(f'Prepared profile changed the job selection: {job.path}')
    files[key] = replace(item, action='replace', payload=data)


def _separate_profile(item: PlannedFile, path: str, job: ResolvedJob, branch: str,
                      io: FileOperationsProtocol) -> PlannedFile:
    if path != prepared_profile_path(job, item.target.path):
        raise TargetError(f'Invalid prepared profile location for {job.path}')
    target = capture_file(path, io)
    if target.destination:
        raise TargetError(f'Existing prepared profile destination: {path}')
    if item.source_version or item.projection:
        return replace(item, target=target, action='create')
    history = SourceHistory(os.path.dirname(job.conductor_path), io)
    prior = history.projection(item.target.path)
    if prior and prior.prepared_owner:
        raise TargetError(f'Already prepared profile: {item.target.path}')
    conductor = history.document('conductor', job.conductor_path)
    model, digest = history.profile(item.target.path, conductor)
    return PlannedFile(target, 'profile', 'create', sources=(item.target,),
                       dependencies=(conductor.reference, model.reference),
                       projection=ProfileProjection(branch, digest, primary=item.target.path))


def _prepare_profiles(decision: WorkEffects, jobs: tuple[WorkJob, ...], files: dict[str, PlannedFile],
                      io: FileOperationsProtocol, env: EnvironmentSnapshot) -> set[tuple[str, str]]:
    """Return exact selected stages covered by validated, work-specific replacements."""
    job = decision.job.selection.job
    covered: set[tuple[str, str]] = set()
    catalogs = [item for item in decision.files if item.artifact_kind == 'prefix_catalog']
    if not decision.prepared and not catalogs:
        return covered
    path = os.path.join(job.layout.work_dir, REQUEST_PREFIXES_FILENAME)
    if len(catalogs) != 1 or catalogs[0].target.path != path or not decision.prepared:
        raise TargetError(f'Missing prepared profile or matching prefix catalog: {path}')
    catalog = catalogs[0]
    required: set[tuple[str, str]] = set()
    addresses: set[PrefixAddress] = set()
    seen: set[str] = set()
    redirects: dict[str, str] = {}
    for candidate in decision.prepared:
        key = os.path.normcase(candidate.instead_of or candidate.path)
        users = {other for other in jobs for entry in other.entries if os.path.normcase(entry.target.profile_path) == key}
        if decision.job not in users or (not candidate.instead_of and len(users) > 1) or key in seen:
            raise TargetError(f'Unselected, shared or duplicate prepared profile: {candidate.path}')
        seen.add(key)
        item = files[key]
        ordinary = item.payload or verified_snapshot(item.target, io).data
        entry = next(e for e in decision.job.entries if os.path.normcase(e.target.profile_path) == key)
        if not entry.branch:
            raise TargetError(f'Missing released profile: {candidate.path}')
        if candidate.instead_of:
            if os.path.normcase(candidate.path) in files:
                raise TargetError(f'Conflicting prepared profile: {candidate.path}')
            for other in jobs:
                selected = other.selection.job
                selected.layout.check_paths((candidate.path,), (e.relative_path for e in selected.entries),
                                            include_cache=selected.conductor.cache_enabled)
            item = _separate_profile(item, candidate.path, job, entry.branch, io)
            redirects[key] = candidate.path
        if item.action == 'unchanged' and hashlib.sha256(candidate.payload).hexdigest() != item.target.digest:
            raise TargetError(f'Conflicting existing profile: {candidate.path}')
        projection = item.projection
        if not projection:
            if not item.payload:
                raise TargetError(f'Missing ordinary projection: {candidate.path}')
            projection = ProfileProjection(entry.branch, hashlib.sha256(item.payload).hexdigest())
        updated = replace(item, payload=candidate.payload,
                          projection=replace(projection, prepared_owner=job.layout.owner_digest))
        try:
            profile = selected_profile(updated, io, env)
            stages = {name for name, stage in profile.stages.items()
                      if compile_prompt(name, stage.system, stage.user).uses_prefix}
        except ConfigValidationError:
            raise TargetError(f'Invalid prepared profile: {candidate.path}') from None
        if not stages:
            raise TargetError(f'Prepared profile does not select prefixes: {candidate.path}')
        # A catalog can replace user templates, never endpoint credentials,
        # validation, system instructions or unrelated stage settings.
        source = tomllib.loads(ordinary.decode())
        prepared = tomllib.loads(candidate.payload.decode())
        for name in stages:
            if entry.active.stages[name].setup_errors():
                raise TargetError(f'Unresolved setup in prepared profile: {candidate.path}')
            prepared[name]['prompts']['user'] = source[name]['prompts']['user']
        if prepared != source:
            raise TargetError(f'Prepared profile changed unrelated settings: {candidate.path}')
        covered.update((entry.target.profile_path, stage) for stage in stages)
        for entry in decision.job.entries:
            if os.path.normcase(entry.target.profile_path) == key:
                required.update((entry.target.relative_path, stage) for stage in stages)
                addresses.update((entry.target.relative_path, stage, leaf) for stage in stages for leaf in entry.paths)
        files[os.path.normcase(candidate.path)] = replace(
            updated, pending_prompts=tuple(p for p in item.pending_prompts if p[0] not in stages))
    if redirects and job.layout.job_kind == 'manifest':
        _redirect_manifest(job, files, redirects, io)
    try:
        data = catalog.payload if catalog.payload is not None else verified_snapshot(catalog.target, io).data
        parsed = parse_prefix_catalog(data.decode(), job.layout.owner_digest)
    except (TargetError, UnicodeError):
        raise TargetError(f'Invalid prepared prefix catalog: {path}') from None
    if set(parsed.bindings) != required or set(parsed.prefixes) != addresses:
        raise TargetError(f'Prefix catalog does not match the selected files, stages and paths: {path}')
    return covered


def _destinations(job: ResolvedJob) -> dict[str, set[str]]:
    """Limit work writes to the selected inventory, including superseded owner and cache paths."""
    layout = job.layout
    cache: set[str] = set()
    if job.conductor.cache_enabled:
        cache.update(layout.cache_path(stage) for stage in NATIVE_STAGES)
        cache.update(os.path.join(layout.cache_dir, CACHE_FILENAME_TEMPLATE.format(operation=operation))
                     for operation in (OPERATION_TRANSLATION, OPERATION_VERIFICATION))
    return {
        'cache': cache,
        'work_owner': {layout.owner_path, os.path.join(layout.work_dir, RESULT_OWNER_FILENAME)},
        'progress': {layout.progress_path},
        'prefix_catalog': {os.path.join(layout.work_dir, REQUEST_PREFIXES_FILENAME)},
        'stage_view': {layout.view_path(stage, entry.relative_path) for entry in job.entries for stage in NATIVE_STAGES},
        'leaf_sidecar': {layout.view_path(LEAVES_DIR_NAME, entry.relative_path) for entry in job.entries},
    }


def combine_work(plan: VerifiedMigrationPlan, jobs: tuple[WorkJob, ...],
                 reply: tuple[WorkEffects, ...] | WorkRefusal, io: FileOperationsProtocol,
                 env: EnvironmentSnapshot) -> VerifiedMigrationPlan:
    """Require complete job coverage and scope the returned effects before publication."""
    if isinstance(reply, WorkRefusal):
        if not isinstance(reply.reason, RefusalReason):
            raise TypeError('Invalid work refusal')
        if reply.job not in jobs:
            raise TargetError('Work refusal refers to an unselected job.')
        raise TargetError(f'Work migration refused: {reply.reason.value}: {reply.job.selection.job.path}')
    if not isinstance(reply, tuple) or not all(isinstance(effect, WorkEffects) for effect in reply):
        raise TypeError('Invalid work response')
    if tuple(effect.job for effect in reply) != jobs:
        raise TargetError('Work migration did not cover the exact selection.')
    files = {os.path.normcase(item.target.path): item for item in plan.files}
    locks = set(plan.locks)
    inputs = list(plan.inputs)
    owners = []
    notices = list(plan.notices)
    for decision in reply:
        job = decision.job.selection.job
        layout = job.layout
        pending = {(entry.target.profile_path, stage) for entry in decision.job.entries
                   for stage, _ in entry.pending_prompts}
        verified = set(decision.verified_prompts)
        if not verified <= pending or len(verified) != len(decision.verified_prompts):
            raise TargetError(f'Unexpected prompt proof: {job.path}')
        covered = _prepare_profiles(decision, jobs, files, io, env)
        if pending - verified - covered:
            raise TargetError(f'Missing prompt proof: {job.path}')
        for selected, stage in pending:
            key = os.path.normcase(selected)
            item = files[key]
            # A redirect cannot approve installation of the unverified ordinary sibling.
            if (selected, stage) in verified or item.action == 'unchanged':
                files[key] = replace(item, pending_prompts=tuple(p for p in item.pending_prompts if p[0] != stage))
        if layout.job_kind == 'json':
            for candidate in decision.prepared:
                if candidate.instead_of:
                    notices.append(f'Select the prepared profile for {job.path} with --profile "{candidate.path}".')
        inputs.extend(decision.inputs)
        allowed = set(layout.lock_paths(include_cache=job.conductor.cache_enabled))
        allowed.update(proof.path for proof in decision.inputs if proof.destination)
        if not allowed.issuperset(decision.locks):
            raise TargetError(f'Unexpected work lock: {job.path}')
        locks.update(decision.locks)
        destinations = _destinations(job)
        for item in decision.files:
            path = item.target.path
            key = os.path.normcase(path)
            if path not in destinations.get(item.artifact_kind, set()):
                raise TargetError(f'Unselected work or cache destination: {path}')
            if item.artifact_kind != 'cache' and item.owner_digest != layout.owner_digest:
                raise TargetError(f'Unselected work destination or incompatible owner: {path}')
            if key in files:
                raise TargetError(f'Conflicting work destination: {path}')
            files[key] = item
            if item.owner_digest is not None:
                owners.append((path, item.owner_digest))
    if any(item.pending_prompts for item in files.values()):
        raise TargetError('Missing prompt proof for a selected or sibling profile.')
    return replace(plan, files=tuple(files.values()), inputs=tuple(inputs), locks=tuple(sorted(locks)),
                   owners=tuple(owners), notices=tuple(notices))
