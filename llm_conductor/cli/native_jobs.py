"""Resolve the native JSON/manifest job selection and prepare read-only inputs."""
from __future__ import annotations

import os
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping, cast

from llm_conductor.cli.draft_validate import (
    compare_draft_markers,
    compare_json_structure,
)
from llm_conductor.cli.glossary import GlossaryResolver
from llm_conductor.cli.paths import (
    is_inside,
    manifest_relative_identity,
    resolve_under_base,
)
from llm_conductor.cli.work_layout import NativeWorkLayout
from llm_conductor.constants import (
    CONTEXT_FILENAME,
    GLOSSARY_FILENAME,
    LEGACY_LIST_EXTENSION,
    MANIFEST_EXTENSION,
    NATIVE_RUN_STAGES,
    NATIVE_STAGES,
    PROFILE_FILENAME,
    RESULT_DIR_NAME,
    RUN_STAGE_ALL,
    STAGE_REFINE,
)
from llm_conductor.core.io import parse_json_with_duplicate_count, safe_read_file
from llm_conductor.core.migration_guard import require_no_migration
from llm_conductor.core.native_identity import validate_json_value
from llm_conductor.core.paths import (
    PathInspection,
    canonical_path,
    host_relative_path,
    validate_path_text,
)
from llm_conductor.exceptions import (
    ConfigValidationError,
    FileOperationError,
    TargetError,
)
from llm_conductor.interfaces import (
    FileOperationsProtocol,
    Logger,
    NativeReadServicesFactoryProtocol,
    PromptReadinessProtocol,
    TomlReaderProtocol,
)
from llm_conductor.native_config import NativeConductor, NativeProfile, resolve_context
from llm_conductor.schema import MANIFEST_SCHEMA


@dataclass(frozen=True)
class JobOptions:
    """Explicit invocation selections; absent values retain their precedence."""

    stage: str | None = None
    profile: str | None = None
    context: str | None = None
    glossary: str | None = None
    work_dir: str | None = None
    cache_dir: str | None = None
    log_level: str | None = None
    no_cache: bool = False

    def manifest_conflicts(self) -> tuple[str, ...]:
        """Return job flags that a manifest must supply itself."""
        return tuple('--' + field.replace('_', '-') for field in
                     ('stage', 'profile', 'context', 'glossary', 'work_dir', 'cache_dir')
                     if getattr(self, field) is not None)


@dataclass(frozen=True)
class JobEntry:
    """One file's fully resolved selectors and portable identity."""

    input_path: str
    relative_path: str
    stage: str
    profile_path: str
    context_path: str | None = None
    glossary_path: str | None = None
    draft_path: str | None = None

    @property
    def selected_stages(self) -> tuple[str, ...]:
        """Return recorded stages that will execute for this entry."""
        return NATIVE_STAGES if self.stage == RUN_STAGE_ALL else (self.stage,)

    @property
    def required_stages(self) -> tuple[str, ...]:
        """Include the transform dependency when refining accepted transform work."""
        if self.stage == STAGE_REFINE and self.draft_path is None:
            return NATIVE_STAGES
        return self.selected_stages

    def protected_inputs(self) -> tuple[str, ...]:
        """All selected physical resources for the entry."""
        return tuple(path for path in (self.input_path, self.profile_path, self.context_path,
                                       self.glossary_path, self.draft_path) if path is not None)


@dataclass(frozen=True)
class ResolvedJob:
    """One job and its read-only, resolved configuration and work layout."""

    path: str
    conductor_path: str
    conductor: NativeConductor
    layout: NativeWorkLayout
    entries: tuple[JobEntry, ...]
    default_resources: tuple[str, ...] = ()

    @property
    def protected_inputs(self) -> tuple[str, ...]:
        """Files that every output guard must protect."""
        return tuple(dict.fromkeys((self.path, self.conductor_path, *self.default_resources, *(
            path for entry in self.entries for path in entry.protected_inputs()
        ))))


@dataclass(frozen=True)
class PreparedEntry:
    """Resolved context, glossary and configuration after input validation."""

    entry: JobEntry
    profile: NativeProfile
    context: Mapping[str, Any] | None
    glossary: Mapping[str, str] | None


@dataclass(frozen=True)
class PreparedJob:
    """Read-only preparation result consumed by a native command handler."""

    job: ResolvedJob
    entries: tuple[PreparedEntry, ...]


def _existing_resource(directory: str, filename: str) -> str | None:
    candidate = os.path.join(directory, filename)
    return candidate if os.path.isfile(candidate) else None


def _resolve_resource(value: str | None, base: str) -> str | None:
    if value is None:
        return None
    try:
        path = resolve_under_base(base, validate_path_text(value))
        inside = is_inside(canonical_path(path), canonical_path(base))
    except (ValueError, OSError) as exc:
        raise TargetError(f'Invalid manifest path: {exc}') from exc
    if not inside:
        raise TargetError(f'Manifest path resolves outside the manifest directory: {value}')
    return path


def _explicit_path(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return os.path.abspath(validate_path_text(value))
    except (ValueError, OSError) as exc:
        raise TargetError(str(exc)) from exc


def read_native_document(reader: TomlReaderProtocol, path: str, description: str, *,
                         allow_utf8_bom: bool = False) -> Mapping[str, Any]:
    """Read one guarded native TOML resource with role-specific BOM handling."""
    require_no_migration(canonical_path(path))
    return reader.read_document(path, description, allow_utf8_bom=allow_utf8_bom)


def configured_read_services(conductor: NativeConductor, factory: NativeReadServicesFactoryProtocol
                             ) -> tuple[TomlReaderProtocol, FileOperationsProtocol, Logger]:
    """Use the effective command settings for all post-bootstrap reads."""
    return factory(conductor.file_operation_timeout_seconds, conductor.large_file_threshold_mib,
                   conductor.log_level)


def _read_json_material(path: str, description: str, file_ops: FileOperationsProtocol, logger: Logger,
                        *, warn_duplicates: bool) -> Any:
    text = cast(str, safe_read_file(path, description, file_ops, logger, critical=True, as_text=True))
    try:
        value, duplicates = parse_json_with_duplicate_count(text)
        if value is None:
            raise ValueError('The JSON root must not be null.')
        validate_json_value(value)
    except (ValueError, TypeError, RecursionError) as exc:
        raise TargetError(f'Invalid {description} {path}: {exc}') from exc
    if warn_duplicates and duplicates:
        logger.warning(f'{path}: {duplicates} duplicate key(s); last value wins.')
    return value


class NativeJobResolver:
    """Resolve native job selectors and validate inputs before any model call or write."""

    def __init__(self, reader: TomlReaderProtocol, services_factory: NativeReadServicesFactoryProtocol,
                 *, environ: Mapping[str, str] | None = None):
        self._reader = reader
        self._services_factory = services_factory
        self._environ = environ

    def resolve(self, job_path: str, conductor_path: str, options: JobOptions) -> ResolvedJob:
        """Resolve paths and effective per-entry selections without reading job data."""
        path = _explicit_path(job_path)
        assert path is not None
        if not os.path.isfile(path):
            raise TargetError(f'Job {path} not found.')
        extension = os.path.splitext(path)[1].lower()
        if extension == LEGACY_LIST_EXTENSION:
            raise TargetError('List manifests are unsupported; use a versioned TOML manifest with [[jobs]].')
        if extension == MANIFEST_EXTENSION and (conflicts := options.manifest_conflicts()):
            raise TargetError(f'Job flags {", ".join(conflicts)} belong in the manifest.')
        conductor_path = os.path.abspath(conductor_path)
        conductor_dir = os.path.dirname(conductor_path)
        try:
            conductor = NativeConductor.from_toml(
                read_native_document(self._reader, conductor_path, 'conductor configuration'), conductor_path)
        except FileOperationError as exc:
            raise ConfigValidationError(str(exc)) from exc
        base = os.path.dirname(path)
        if extension == MANIFEST_EXTENSION:
            bootstrap = conductor.with_session(log_level=options.log_level, cache_dir=conductor.cache_dir,
                                               no_cache=options.no_cache)
            reader, _, _ = configured_read_services(bootstrap, self._services_factory)
            try:
                manifest = MANIFEST_SCHEMA.resolve_document(
                    read_native_document(reader, path, 'job manifest', allow_utf8_bom=True), path)
            except ConfigValidationError as exc:
                raise TargetError(str(exc)) from exc
            entries = self._manifest_entries(manifest, base, conductor_dir)
            work = self._directory(manifest.get('work_dir'), base)
            cache = self._directory(manifest.get('cache_dir'), base)
            log_level = options.log_level or manifest.get('log_level')
            kind = 'manifest'
        else:
            stage = options.stage or RUN_STAGE_ALL
            if stage not in NATIVE_RUN_STAGES:
                raise TargetError(f'Unknown stage: {stage}')
            entries = (JobEntry(
                path, os.path.basename(path), stage,
                _explicit_path(options.profile) or os.path.join(conductor_dir, PROFILE_FILENAME),
                _explicit_path(options.context) or _existing_resource(base, CONTEXT_FILENAME)
                or _existing_resource(conductor_dir, CONTEXT_FILENAME),
                _explicit_path(options.glossary) or _existing_resource(base, GLOSSARY_FILENAME),
            ),)
            work = _explicit_path(options.work_dir)
            cache = _explicit_path(options.cache_dir)
            log_level = options.log_level
            kind = 'json'
        self._check_entries(entries)
        work_root = work or os.path.join(conductor_dir, RESULT_DIR_NAME, os.path.basename(path))
        cache_root = cache or conductor.cache_dir
        require_no_migration(work_root)
        layout = NativeWorkLayout.resolve(path, kind, work_root, cache_root,
                                          include_cache=conductor.cache_enabled and not options.no_cache)
        conductor = conductor.with_session(log_level=log_level, cache_dir=layout.cache_dir, no_cache=options.no_cache)
        include_cache = conductor.cache_enabled
        if include_cache:
            require_no_migration(cache_root)
        default_resources = tuple(candidate for directory, filename in (
            (base, CONTEXT_FILENAME), (base, GLOSSARY_FILENAME), (conductor_dir, CONTEXT_FILENAME),
            (conductor_dir, PROFILE_FILENAME),
        ) if (candidate := _existing_resource(directory, filename)) is not None)
        job = ResolvedJob(path, conductor_path, conductor, layout, entries, default_resources)
        job.layout.check_paths(job.protected_inputs, (entry.relative_path for entry in entries), include_cache=include_cache)
        _, file_ops, logger = configured_read_services(conductor, self._services_factory)
        job.layout.check_owner(file_ops, logger)
        return job

    @staticmethod
    def _directory(value: str | None, base: str) -> str | None:
        if value is None:
            return None
        try:
            return os.path.abspath(os.path.join(base, validate_path_text(value)))
        except (ValueError, OSError) as exc:
            raise TargetError(f'Invalid manifest directory: {exc}') from exc

    @staticmethod
    def _manifest_entries(manifest: Mapping[str, Any], base: str, conductor_dir: str) -> tuple[JobEntry, ...]:
        profile = _resolve_resource(manifest.get('profile'), base) or os.path.join(conductor_dir, PROFILE_FILENAME)
        context = (_resolve_resource(manifest.get('context'), base) or _existing_resource(base, CONTEXT_FILENAME)
                   or _existing_resource(conductor_dir, CONTEXT_FILENAME))
        glossary = _resolve_resource(manifest.get('glossary'), base) or _existing_resource(base, GLOSSARY_FILENAME)
        entries = []
        for row in manifest['jobs']:
            if 'stage' in row and 'draft' in row:
                raise TargetError('A manifest job with a draft implies refine; omit its stage.')
            original = _resolve_resource(row['input'], base)
            assert original is not None
            draft = _resolve_resource(row.get('draft'), base)
            entries.append(JobEntry(
                original, manifest_relative_identity(original, base),
                STAGE_REFINE if draft is not None else row.get('stage', manifest['stage']),
                _resolve_resource(row.get('profile'), base) or profile,
                _resolve_resource(row.get('context'), base) or context,
                _resolve_resource(row.get('glossary'), base) or glossary, draft,
            ))
        return tuple(entries)

    @staticmethod
    def _check_entries(entries: tuple[JobEntry, ...]) -> None:
        relative_paths: set[str] = set()
        inspection = PathInspection()
        physical_paths: set[str] = set()
        identities: set[tuple[int, int]] = set()
        for entry in entries:
            try:
                if '\\' in entry.relative_path:
                    raise ValueError('A native portable file identity uses slash separators.')
                key = os.path.normcase(host_relative_path(entry.relative_path))
                info = inspection.inspect(entry.input_path)
            except (ValueError, OSError) as exc:
                raise TargetError(f'Invalid job file identity: {entry.relative_path}') from exc
            if key in relative_paths or info.physical in physical_paths or info.identity in identities:
                raise TargetError(f'Duplicate job input or colliding output: {entry.input_path}')
            relative_paths.add(key)
            physical_paths.add(info.physical)
            if info.identity is not None:
                identities.add(info.identity)

    def prepare(self, job: ResolvedJob, check_prompt: PromptReadinessProtocol, *, can_call_api: bool,
                warn_duplicates: bool = False) -> PreparedJob:
        """Load all selected inputs and profiles before a native stage may execute."""
        reader, file_ops, logger = configured_read_services(job.conductor, self._services_factory)
        profiles: dict[str, NativeProfile] = {}
        contexts: dict[str, Mapping[str, Any]] = {}
        glossaries: dict[str, Mapping[str, str]] = {}
        entries = []
        errors: list[str] = []
        for entry in job.entries:
            profile_key = canonical_path(entry.profile_path)
            if profile_key not in profiles:
                try:
                    profiles[profile_key] = NativeProfile.from_toml(
                        read_native_document(reader, entry.profile_path, 'model profile'), source=entry.profile_path,
                        environ=self._environ,
                    )
                except FileOperationError as exc:
                    raise ConfigValidationError(str(exc)) from exc
            profile = profiles[profile_key]
            errors.extend(f'{entry.relative_path}: {error}' for error in
                          profile.readiness_errors(entry.required_stages, check_prompt))
            if can_call_api:
                for stage in entry.selected_stages:
                    profile.stages[stage].api.require_credentials(stage)
            context = None
            if entry.context_path is not None:
                context_key = canonical_path(entry.context_path)
                if context_key not in contexts:
                    contexts[context_key] = resolve_context(
                        read_native_document(reader, entry.context_path, 'context catalog', allow_utf8_bom=True),
                        entry.context_path)
                context = contexts[context_key]
            glossary = None
            if entry.glossary_path is not None:
                glossary_key = canonical_path(entry.glossary_path)
                if glossary_key not in glossaries:
                    terms = GlossaryResolver(file_ops, logger).load_path(entry.glossary_path).terms
                    glossaries[glossary_key] = MappingProxyType(terms)
                glossary = glossaries[glossary_key]
            original = _read_json_material(entry.input_path, 'job input', file_ops, logger,
                                           warn_duplicates=warn_duplicates)
            draft = None
            if entry.draft_path is not None:
                draft = _read_json_material(entry.draft_path, 'frozen draft', file_ops, logger,
                                            warn_duplicates=warn_duplicates)
                issues = compare_json_structure(original, draft)
                if not issues:
                    issues = compare_draft_markers(original, draft, profile.content)
                if issues:
                    raise TargetError(f'Invalid frozen draft {entry.draft_path}:\n' + '\n'.join(issues))
            entries.append(PreparedEntry(entry, profile, context, glossary))
        if errors:
            raise ConfigValidationError('\n'.join(errors))
        return PreparedJob(job, tuple(entries))
