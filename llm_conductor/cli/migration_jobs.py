"""Offline job selection and manifest conversion before any work-state migration."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, replace
from typing import Any, Mapping

from llm_conductor.cli.draft_validate import (
    compare_draft_markers,
    compare_json_structure,
)
from llm_conductor.cli.glossary import validate_glossary
from llm_conductor.cli.locations import NativeConfigLocations
from llm_conductor.cli.migration_plan import (
    ReleasedSelection,
    capture_file,
    check_profile_grammar,
    copy_notice,
    plan_catalog,
    profile_destination,
    profile_target,
    read_migration_document,
    verified_snapshot,
)
from llm_conductor.cli.native_jobs import (
    JobEntry,
    JobOptions,
    NativeJobResolver,
    ResolvedJob,
    explicit_job_path,
    read_json_material,
)
from llm_conductor.cli.paths import is_inside
from llm_conductor.constants import (
    CONTEXT_FILENAME,
    GLOSSARY_FILENAME,
    LEGACY_LIST_EXTENSION,
    LLM_CONFIG_FILENAME,
    MANIFEST_EXTENSION,
    MIGRATION_PROFILE_VERSION,
    MIGRATION_SOURCE_VERSION,
    MIGRATION_STRICT_BRANCH,
    MIGRATION_STYLE_BRANCH,
    NATIVE_SOURCE_VERSIONS,
    PROFILE_FILENAME,
    RESULT_DIR_NAME,
    RUN_STAGE_ALL,
    TARGET_CACHE_DIR_NAME,
)
from llm_conductor.core.environment import EnvironmentSnapshot
from llm_conductor.core.migration_sources import SourceHistory
from llm_conductor.core.native_migration_types import (
    FileProof,
    ManifestResources,
    PlannedFile,
    ProfileProjection,
    VerifiedMigrationPlan,
)
from llm_conductor.core.paths import canonical_path, validate_path_text
from llm_conductor.core.request_prefixes import StructuralPath
from llm_conductor.exceptions import ConfigValidationError, ProgressError, TargetError
from llm_conductor.interfaces import FileOperationsProtocol, Logger
from llm_conductor.l10n.native_request import string_leaves
from llm_conductor.migration_config import released_version
from llm_conductor.migration_manifest import (
    STAGES,
    ReleasedManifest,
    parse_manifest,
    project_manifest,
)
from llm_conductor.native_config import NativeConductor, NativeProfile
from llm_conductor.schema import MANIFEST_SCHEMA
from llm_conductor.source_contracts.manifest_114 import ResolvedTarget as LegacyTarget


@dataclass(frozen=True)
class PlannedJob:
    """Configuration contribution only. A job still requires work and cache verification."""

    configuration: VerifiedMigrationPlan
    job: ResolvedJob
    source: ReleasedManifest | None = None
    source_entries: tuple[JobEntry, ...] = ()
    requested_version: str | None = None
    leaf_paths: tuple[tuple[StructuralPath, ...], ...] = field(default=(), repr=False)


class _Inputs:
    """Keep proofs of read-only inputs and missing fallback resources with this selection."""

    def __init__(self, io: FileOperationsProtocol, logger: Logger):
        self.io = io
        self.logger = logger
        self.proofs: dict[str, FileProof] = {}

    def read(self, path: str) -> FileProof:
        if path not in self.proofs:
            self.proofs[path] = capture_file(path, self.io)
        return self.proofs[path]

    def material(self, path: str, role: str) -> Any:
        proof = self.read(path)
        if not proof.destination:
            raise TargetError(f'Missing {role}: {path}')
        snapshot = verified_snapshot(proof, self.io)
        try:
            return read_json_material(path, role, snapshot, self.logger, warn_duplicates=False)
        except TargetError:
            raise TargetError(f'Invalid {role}: {path}') from None

    def validate(self, job: ResolvedJob, profiles: Mapping[str, NativeProfile]) -> tuple[tuple[StructuralPath, ...], ...]:
        glossaries: set[str] = set()
        paths = []
        for entry in job.entries:
            glossary = entry.glossary_path
            if glossary and glossary not in glossaries:
                validate_glossary(self.material(glossary, 'glossary'), glossary)
                glossaries.add(glossary)
            original = self.material(entry.input_path, 'job input')
            paths.append(tuple(path.segments for path, _ in string_leaves(original)))
            if entry.draft_path:
                draft = self.material(entry.draft_path, 'frozen draft')
                rules = profiles[os.path.normcase(entry.profile_path)].content
                if compare_json_structure(original, draft) or compare_draft_markers(original, draft, rules):
                    raise TargetError(f'Invalid frozen draft: {entry.draft_path}')
        return tuple(paths)


def selected_profile(item: PlannedFile, io: FileOperationsProtocol, env: EnvironmentSnapshot) -> NativeProfile:
    """Load an active profile or its verified replacement for this job."""
    try:
        model = tomllib.loads(item.payload.decode()) if item.payload else read_migration_document(item.target, io)
        profile = NativeProfile.from_toml(model, source=item.target.path, environ=env)
        check_profile_grammar(profile)
        return profile
    except (ConfigValidationError, ValueError, OverflowError):
        raise ConfigValidationError(f'Invalid selected profile: {item.target.path}') from None


def _resolve(path: str, config: FileProof, conductor: NativeConductor, document: Mapping[str, Any] | None,
             options: JobOptions, inputs: _Inputs, planned: frozenset[str] = frozenset()) -> ResolvedJob:
    base = os.path.dirname(config.path)
    defaults = {p: os.path.normcase(p) in planned or os.path.isfile(p)
                for p in NativeJobResolver.default_paths(path, base)}
    for candidate, present in defaults.items():
        if not present and os.path.basename(candidate) != PROFILE_FILENAME and inputs.read(candidate).destination:
            raise ProgressError(f'external_change: {candidate}')
    try:
        manifest = MANIFEST_SCHEMA.resolve_document(document, path) if document is not None else None
    except (ConfigValidationError, OverflowError):
        raise TargetError(f'Invalid manifest: {path}') from None
    return NativeJobResolver.resolve_selection(path, config.path, conductor, options, manifest, defaults)


def _resources(entries: tuple[JobEntry, ...]) -> tuple[ManifestResources, ...]:
    return tuple(ManifestResources(entry.context_path, entry.glossary_path) for entry in entries)


def _late_manifest(config: FileProof, manifest: FileProof, document: Mapping[str, Any], inputs: _Inputs,
                   requested: str | None, files: list[PlannedFile]) -> tuple[ReleasedManifest, dict[str, Any], str]:
    """Convert a still-released manifest against already installed, proved profile bindings."""
    base = os.path.dirname(config.path)
    history = SourceHistory(base, inputs.io)
    prior = history.document('conductor', config.path)
    if requested is not None and requested != prior.version:
        raise ProgressError('Selected release contradicts the retained conductor.')
    text = verified_snapshot(manifest, inputs.io).data.decode('utf-8-sig')
    source = parse_manifest(text, manifest.path, base, prior.version, inputs.io, inputs.logger)
    bindings: list[str | None] = []
    copies: dict[str, PlannedFile] = {}
    refs = [prior.reference]
    for row in source.targets:
        strict = isinstance(row, LegacyTarget) and row.strict
        target = profile_destination(row.llm_config, strict=strict)
        model, digest = history.profile(target, prior)
        if model.path != row.llm_config:
            raise ProgressError(f'Unproved original profile for manifest entry: {row.relative_path}')
        refs.append(model.reference)
        if target == os.path.join(base, PROFILE_FILENAME):
            bindings.append(None)
            continue
        if not is_inside(target, source.directory):
            local = os.path.join(source.directory, os.path.basename(target))
            branch = MIGRATION_STRICT_BRANCH if strict else MIGRATION_STYLE_BRANCH
            projection = ProfileProjection(branch, digest, primary=target)
            if local in copies and copies[local].projection != projection:
                raise ProgressError(f'Conflicting local profile origins: {local}')
            if local not in copies:
                active = capture_file(target, inputs.io)
                payload = verified_snapshot(active, inputs.io).data
                proof, action = profile_target(active, local, payload, inputs.io)
                copies[local] = PlannedFile(proof, 'profile', action, payload, sources=(active,),
                                            dependencies=(prior.reference, model.reference), projection=projection)
            target = local
        bindings.append(target)
    data, parsed = project_manifest(document, source, tuple(bindings))
    files.append(PlannedFile(manifest, 'manifest', 'replace', data, source_version=prior.version,
                             proof_dependencies=tuple(dict.fromkeys(refs))))
    files.extend(copies.values())
    return source, parsed, prior.version


def _current(path: str, config: FileProof, settings: Mapping[str, Any], manifest: FileProof | None,
             options: JobOptions, inputs: _Inputs, env: EnvironmentSnapshot, requested: str | None) -> PlannedJob:
    try:
        conductor = NativeConductor.from_toml(settings, config.path)
    except (ConfigValidationError, OverflowError):
        raise ConfigValidationError(f'Invalid native conductor configuration: {config.path}') from None
    files = [PlannedFile(config, 'conductor', 'unchanged')]
    document = None
    source = None
    released = None
    if manifest:
        document = read_migration_document(manifest, inputs.io, allow_utf8_bom=True)
        if 'schema_version' in document:
            files.append(PlannedFile(manifest, 'manifest', 'unchanged'))
        else:
            source, document, released = _late_manifest(config, manifest, document, inputs, requested, files)
    job = _resolve(path, config, conductor, document, options, inputs)
    if not manifest and any(entry.context_path for entry in job.entries):
        history = SourceHistory(os.path.dirname(config.path), inputs.io)
        if history.has_binding('conductor', config.path):
            released = history.document('conductor', config.path).version
    if source:
        _check_layout(source, job, conductor, options)
        entries = _source_entries(source, path, os.path.dirname(config.path), options)
        if _resources(entries) != _resources(job.entries):
            raise TargetError('Manifest conversion changed a selected resource.')
        files = [replace(item, manifest_resources=_resources(entries)) if item.artifact_kind == 'manifest'
                 else item for item in files]
    else:
        entries = ()
    profiles = {os.path.normcase(item.target.path): selected_profile(item, inputs.io, env)
                for item in files if item.artifact_kind == 'profile'}
    contexts: set[str] = set()
    for entry in job.entries:
        key = os.path.normcase(entry.profile_path)
        if key not in profiles:
            item = PlannedFile(capture_file(entry.profile_path, inputs.io), 'profile', 'unchanged')
            profiles[key] = selected_profile(item, inputs.io, env)
            files.append(item)
        if entry.context_path and entry.context_path not in contexts:
            catalog = plan_catalog(capture_file(entry.context_path, inputs.io), inputs.io, released)
            if not catalog:
                raise TargetError(f'Missing selected context: {entry.context_path}')
            files.append(catalog)
            contexts.add(entry.context_path)
    leaf_paths = inputs.validate(job, profiles)
    notices = tuple(error for model in profiles.values() for stage in model.stages.values()
                    for error in stage.setup_errors())
    notices += tuple(copy_notice(item.target.path) for item in files if item.artifact_kind == 'profile' and item.sources)
    plan = VerifiedMigrationPlan(os.path.dirname(config.path), tuple(files),
                                 inputs=tuple(inputs.proofs.values()), notices=notices)
    return PlannedJob(plan, job, source, entries, requested, leaf_paths)


def _source_entries(source: ReleasedManifest | None, path: str, base: str,
                    options: JobOptions) -> tuple[JobEntry, ...]:
    def sibling(directory: str, name: str) -> str | None:
        candidate = os.path.join(directory, name)
        return candidate if os.path.isfile(candidate) else None

    if source:
        return tuple(JobEntry(row.original, row.relative_path, STAGES[row.stage], row.llm_config,
                              row.context or sibling(base, CONTEXT_FILENAME), row.glossary, row.draft)
                     for row in source.targets)
    directory = os.path.dirname(path)
    return (JobEntry(path, os.path.basename(path), options.stage or RUN_STAGE_ALL,
                     explicit_job_path(options.profile) or os.path.join(base, LLM_CONFIG_FILENAME),
                     explicit_job_path(options.context) or
                     sibling(directory, CONTEXT_FILENAME) or sibling(base, CONTEXT_FILENAME),
                     explicit_job_path(options.glossary) or sibling(directory, GLOSSARY_FILENAME)),)


def _check_layout(source: ReleasedManifest, job: ResolvedJob, conductor: NativeConductor,
                  options: JobOptions) -> None:
    base = os.path.dirname(job.conductor_path)
    work = (os.path.join(source.directory, RESULT_DIR_NAME) if source.result2target else
            os.path.join(base, RESULT_DIR_NAME, source.name))
    cache = os.path.join(source.directory, TARGET_CACHE_DIR_NAME) if source.cache2target else conductor.cache_dir
    expected_cache = canonical_path(cache) if job.conductor.cache_enabled else os.path.normcase(os.path.abspath(cache))
    if (job.layout.work_dir != canonical_path(work) or job.layout.cache_dir != expected_cache
            or job.conductor.log_level != (options.log_level or source.verb or conductor.log_level)):
        raise TargetError('Manifest work, cache or logging selection changed.')


def _select_profiles(selection: ReleasedSelection, entries: tuple[JobEntry, ...], source: ReleasedManifest | None,
                     models: Mapping[str, FileProof], docs: Mapping[str, Mapping[str, Any]]
                     ) -> tuple[tuple[JobEntry, ...], tuple[str | None, ...]]:
    """Bind both outputs to the original evidence, then select the effective branch."""
    io = selection.io
    base = os.path.dirname(selection.config.path)
    expected = []
    bindings: list[str | None] = []
    catalogs: dict[str, PlannedFile] = {}
    default = os.path.join(base, PROFILE_FILENAME)
    for index, entry in enumerate(entries):
        name = entry.profile_path
        context = entry.context_path
        if context and context not in catalogs:
            item = plan_catalog(capture_file(context, io), io, selection.version)
            if item is None:
                raise TargetError(f'Missing selected context: {context}')
            catalogs[context] = item
        selection.select(models[name], docs[name], catalogs.get(context) if context else None, for_job=True)
        row = source.targets[index] if source else None
        strict = isinstance(row, LegacyTarget) and row.strict
        target = profile_destination(name, strict=strict)
        if source and target != default and not is_inside(target, source.directory):
            target = selection.local_profile(target, source.directory)
        bindings.append(None if target == default else target)
        expected.append(replace(entry, profile_path=target))

    return tuple(expected), tuple(bindings)


@dataclass(frozen=True, repr=False)
class _ReleasedInputs:
    text: str
    document: dict[str, Any] | None
    source: ReleasedManifest | None
    legacy: bool
    entries: tuple[JobEntry, ...]


def _discover(path: str, base: str, manifest: FileProof | None, options: JobOptions,
              io: FileOperationsProtocol, logger: Logger) -> _ReleasedInputs:
    source = None
    legacy = False
    document = None
    text = ''
    if manifest:
        snapshot = verified_snapshot(manifest, io)
        try:
            text = snapshot.data.decode('utf-8-sig')
            document = tomllib.loads(text)
        except (ValueError, RecursionError, OverflowError):
            raise TargetError(f'Invalid manifest: {path}') from None
        # The older parser accepts both shapes for initial profile discovery.
        source = parse_manifest(text, path, base, MIGRATION_SOURCE_VERSION, io, logger)
        legacy = 'strict' in document or any('strict' in row for row in document['targets'])
    entries = _source_entries(source, path, base, options)
    return _ReleasedInputs(text, document, source, legacy, entries)


@dataclass(frozen=True)
class BatchEvidence:
    """Release decisions and the exact documents that narrowed their interpretation."""

    versions: Mapping[str, str | None]
    proofs: tuple[FileProof, ...] = ()

    def verify(self, plan: VerifiedMigrationPlan) -> None:
        """Require the combined physical plan to retain every deciding snapshot."""
        actual = {item.target.path: item.target for item in plan.files}
        if any(actual.get(proof.path) != proof for proof in self.proofs):
            raise ProgressError('Conflicting configuration snapshots during batch version selection.')


def batch_versions(paths: list[str], config: str, options: JobOptions, requested: str | None,
                   io: FileOperationsProtocol, logger: Logger) -> BatchEvidence:
    """Resolve ambiguity only across jobs sharing the same released profile evidence."""
    versions: dict[str, str | None] = {path: requested for path in paths}
    if len(paths) < 2 or requested:
        return BatchEvidence(versions)
    conductor = capture_file(config, io)
    settings = read_migration_document(conductor, io)
    if 'schema_version' in settings:
        return BatchEvidence(versions, (conductor,))
    groups: list[tuple[set[str], set[str], bool]] = []
    proofs = [conductor]
    for name in paths:
        path = os.path.abspath(name)
        manifest = None
        if os.path.splitext(path)[1].lower() == MANIFEST_EXTENSION:
            manifest = capture_file(path, io)
            proofs.append(manifest)
        data = _discover(path, os.path.dirname(config), manifest, options, io, logger)
        models = {entry.profile_path for entry in data.entries}
        members, legacy = {name}, data.legacy
        for group in groups.copy():
            if models.intersection(group[0]):
                groups.remove(group)
                models.update(group[0])
                members.update(group[1])
                legacy |= group[2]
        groups.append((models, members, legacy))
    for models, members, legacy in groups:
        if len(members) < 2:
            continue
        profiles = [capture_file(model, io) for model in sorted(models)]
        proofs.extend(profiles)
        documents = [read_migration_document(profile, io) for profile in profiles]
        version = released_version(settings, documents[0], None, additional=tuple(documents[1:]), legacy_manifest=legacy)
        versions.update(dict.fromkeys(members, version))
    return BatchEvidence(versions, tuple(proofs))


def _released(path: str, proof: FileProof, settings: Mapping[str, Any], manifest: FileProof | None,
              options: JobOptions, inputs: _Inputs, env: EnvironmentSnapshot,
              source_version: str | None) -> PlannedJob:
    io, logger = inputs.io, inputs.logger
    base = os.path.dirname(proof.path)
    discovered = _discover(path, base, manifest, options, io, logger)
    source, entries, document = discovered.source, discovered.entries, discovered.document
    models = {name: capture_file(name, io) for name in dict.fromkeys(entry.profile_path for entry in entries)}
    docs = {name: read_migration_document(model, io) for name, model in models.items()}
    first, *others = docs.values()
    version = released_version(settings, first, source_version, additional=tuple(others),
                               legacy_manifest=discovered.legacy)
    if manifest and version == MIGRATION_PROFILE_VERSION:
        source = parse_manifest(discovered.text, path, base, version, io, logger)
        entries = _source_entries(source, path, base, options)

    selection = ReleasedSelection(proof, settings, version, io, env)
    expected, bindings = _select_profiles(selection, entries, source, models, docs)
    if source and manifest and document is not None:
        data, document = project_manifest(document, source, bindings)
        selection.add(PlannedFile(manifest, 'manifest', 'replace', data, source_version=version,
                                  manifest_resources=_resources(entries)))
    else:
        options = replace(options, profile=bindings[0])
    payload = selection.files[os.path.normcase(proof.path)].payload
    assert payload is not None
    conductor = NativeConductor.from_toml(tomllib.loads(payload.decode()), proof.path)
    job = _resolve(path, proof, conductor, document, options, inputs, frozenset(selection.files))
    if job.entries != expected:
        raise TargetError('Manifest conversion changed a selected job resource or stage.')
    if source:
        _check_layout(source, job, conductor, options)
    profiles = {key: selected_profile(file, io, env) for key, file in selection.files.items()
                if file.artifact_kind == 'profile' and file.payload is not None}
    leaf_paths = inputs.validate(job, profiles)
    job.layout.check_paths((item.target.path for item in selection.files.values()),
                           (entry.relative_path for entry in job.entries), include_cache=job.conductor.cache_enabled)
    return PlannedJob(selection.plan(tuple(inputs.proofs.values())), job, source, entries, leaf_paths=leaf_paths)


def plan_job(app_dir: str, path: str, io: FileOperationsProtocol, logger: Logger, *,
             config: str | None = None, options: JobOptions | None = None, source_version: str | None = None,
             environ: Mapping[str, str] | None = None) -> PlannedJob:
    """Plan the configuration part of a single JSON or manifest job offline.

    Args:
        app_dir: Entry point directory for the default conductor.
        path: Job selected from the invocation directory.
        io: Reader for verified configuration and job inputs.
        logger: Read services for the released parsers.
        config: Explicit conductor path.
        options: Session and JSON overrides. Manifests own their resource bindings.
        source_version: Explicit release when the source documents are ambiguous.
        environ: Environment captured once for all selected profiles.

    Returns:
        Checked configuration effects and job selectors for a later combined plan.
        This function never installs a partial job or claims existing work.
    """
    options = options or JobOptions()
    if source_version is not None and source_version not in NATIVE_SOURCE_VERSIONS:
        raise ConfigValidationError('Unsupported --source-version.')
    try:
        path = os.path.abspath(validate_path_text(path))
    except ValueError:
        raise TargetError('Invalid job path.') from None
    extension = os.path.splitext(path)[1].lower()
    if extension == LEGACY_LIST_EXTENSION:
        raise TargetError('List manifests are unsupported.')
    if extension == MANIFEST_EXTENSION and options.manifest_conflicts():
        raise TargetError('Job flags belong in the manifest.')
    env = EnvironmentSnapshot(environ)
    locations = NativeConfigLocations.resolve(app_dir, config, options.profile, env)
    proof = capture_file(locations.conductor_path, io)
    settings = read_migration_document(proof, io)
    inputs = _Inputs(io, logger)
    manifest = capture_file(path, io) if extension == MANIFEST_EXTENSION else None
    if 'schema_version' in settings:
        return _current(path, proof, settings, manifest, options, inputs, env, source_version)
    return _released(path, proof, settings, manifest, options, inputs, env, source_version)
