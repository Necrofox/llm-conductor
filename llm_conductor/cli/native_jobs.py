"""Resolve the native JSON/manifest job selection and prepare read-only inputs."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

from llm_conductor.cli.draft_validate import (
    compare_draft_markers,
    compare_json_structure,
)
from llm_conductor.cli.glossary import validate_glossary
from llm_conductor.cli.paths import (
    is_inside,
    resolve_under_base,
)
from llm_conductor.cli.work_layout import NativeWorkLayout
from llm_conductor.constants import (
    CONTEXT_FILENAME,
    DEFAULT_FILE_OPERATION_TIMEOUT,
    DEFAULT_LARGE_FILE_THRESHOLD_MB,
    DEFAULT_LOG_LEVEL,
    GLOSSARY_FILENAME,
    LEGACY_LIST_EXTENSION,
    MANIFEST_EXTENSION,
    NATIVE_RUN_STAGES,
    NATIVE_STAGES,
    PROFILE_FILENAME,
    REQUEST_PREFIXES_FILENAME,
    RESULT_DIR_NAME,
    RUN_STAGE_ALL,
    STAGE_REFINE,
    STAGE_TRANSFORM,
)
from llm_conductor.core.input_snapshot import (
    InputSnapshot,
    InputStamp,
    read_input_snapshot,
    recheck_input_stamps,
)
from llm_conductor.core.io import parse_json_with_duplicate_count
from llm_conductor.core.migration_guard import require_no_migration
from llm_conductor.core.native_identity import (
    freeze_json,
    thaw_json,
    validate_json_value,
)
from llm_conductor.core.paths import (
    PathInspection,
    canonical_path,
    host_relative_path,
    native_relative_identity,
    valid_native_key_path,
    valid_native_relative_path,
    validate_path_text,
)
from llm_conductor.core.request_prefixes import (
    PrefixCatalog,
    load_prefix_catalog,
    read_prefix_snapshot,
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
from llm_conductor.l10n.context import KeyPath
from llm_conductor.l10n.native_acceptance import (
    BlockedLeaf,
    LeafAddress,
    LeafAssessment,
    Selection,
)
from llm_conductor.l10n.native_context import NativeContext
from llm_conductor.l10n.native_identity import (
    Fingerprint,
    input_digest,
    source_digest,
    stage_fingerprint,
)
from llm_conductor.l10n.native_prompt import (
    CompiledPrompt,
    PromptSyntaxError,
    compile_prompt,
)
from llm_conductor.l10n.native_request import (
    NativeGlossary,
    NativeLeafRequest,
    content_digest,
    prepare_native_request,
    string_leaves,
)
from llm_conductor.l10n.native_validation import LeafValidator, ResponsePolicy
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
    default_selection: tuple[tuple[str, bool], ...] = ()
    selection_stamps: tuple[tuple[str, InputStamp], ...] = ()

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
    _original: Any = field(repr=False)
    _draft: Any = field(repr=False)
    prompts: Mapping[str, CompiledPrompt]
    context_selector: NativeContext
    glossary_selector: NativeGlossary
    source_digest: str = field(init=False)
    draft_digest: str | None = field(init=False)
    fingerprints: Mapping[str, Fingerprint] = field(init=False)
    policy: ResponsePolicy = field(init=False, repr=False)

    def __post_init__(self) -> None:
        source = source_digest(self._original)
        draft = source_digest(self._draft) if self.entry.draft_path is not None else None
        object.__setattr__(self, 'source_digest', source)
        object.__setattr__(self, 'draft_digest', draft)
        object.__setattr__(self, 'fingerprints', MappingProxyType({
            name: stage_fingerprint(self.profile.stages[name], template, self.profile.content, source)
            for name, template in self.prompts.items()
        }))
        object.__setattr__(self, 'policy', ResponsePolicy.resolve(
            self.profile.validation, self.profile.content, self.glossary_selector))
        object.__setattr__(self, '_original', freeze_json(self._original))
        object.__setattr__(self, '_draft', freeze_json(self._draft))

    def prepare_request(self, stage: str, path: KeyPath, value: str,
                        catalog: PrefixCatalog | None) -> NativeLeafRequest | None:
        """Render a current or preview input against the verified reference and prefix."""
        template = self.prompts[stage]
        prefix = None
        if template.uses_prefix and catalog is not None:
            prefix = catalog.lookup(self.entry.relative_path, stage, path.segments)
        return prepare_native_request(
            stage=self.profile.stages[stage], template=template, relative_path=self.entry.relative_path,
            path=path, value=value, original=self._read_leaf(self._original, path),
            context=self.context_selector, glossary=self.glossary_selector,
            rules=self.profile.content, request_prefix=prefix,
        )

    @staticmethod
    def _read_leaf(tree: Any, path: KeyPath) -> Any:
        if not valid_native_key_path(path.segments):
            raise TargetError('Invalid native leaf address.')
        try:
            for segment in path.segments:
                if isinstance(segment, int):
                    if not isinstance(tree, tuple):
                        raise TargetError('Native index requires an array container.')
                    tree = tree[segment]
                else:
                    if not isinstance(tree, Mapping):
                        raise TargetError('Native key requires an object container.')
                    tree = tree[segment]
        except (KeyError, IndexError, TypeError) as exc:
            raise TargetError('Unknown native leaf address.') from exc
        return tree

    def assess(self, stage: str, path: KeyPath, catalog: PrefixCatalog | None,
               transform: Selection | None = None) -> LeafAssessment | BlockedLeaf | None:
        """Prepare one required stage in this immutable entry.

        Args:
            stage: Required stage name.
            path: Structural address in the verified tree.
            catalog: Verified prefixes from the same job snapshot.
            transform: Current checked selection for dependent refine.

        Returns:
            Assessment for a real input, a blocked dependency or None for a skip.

        Raises:
            TargetError: Invalid address or missing source for a refine-only target.
        """
        refine = stage == STAGE_REFINE
        transform_fingerprint = None
        if refine and self.draft_digest is None:
            original = self._read_leaf(self._original, path)
            if not isinstance(original, str):
                raise TargetError('A native request requires a string leaf.')
            if transform is None and self.entry.stage == STAGE_REFINE:
                raise TargetError('Refine requires an eligible transform or a frozen draft.')
            address = LeafAddress(self.entry.relative_path, path.segments, stage)
            transform_fingerprint = self.fingerprints[STAGE_TRANSFORM].digest
            if (transform is None or not transform.supplies(address, self.policy, transform_fingerprint)
                    or transform.proof is None or transform.proof.input_digest != input_digest(original)):
                return BlockedLeaf(address, self.policy)
            value = transform.answer.value
        else:
            value = self._read_leaf(self._draft if refine else self._original, path)
        if not isinstance(value, str):
            raise TargetError('A native request requires a string leaf.')
        request = self.prepare_request(stage, path, value, catalog)
        if request is None:
            return None
        return LeafAssessment(LeafValidator(request, self.policy), self.fingerprints[stage].digest,
                              transform=transform, transform_fingerprint=transform_fingerprint,
                              draft_digest=self.draft_digest if refine else None)

    @property
    def original(self) -> Any:
        """Return a detached JSON view of the verified source."""
        return thaw_json(self._original)

    @property
    def draft(self) -> Any:
        """Return a detached JSON view of the verified independent draft."""
        return thaw_json(self._draft)


@dataclass(frozen=True)
class PreparedJob:
    """Read-only preparation result consumed by a native command handler."""

    job: ResolvedJob
    entries: tuple[PreparedEntry, ...]
    prefix_catalog: PrefixCatalog | None
    input_stamps: tuple[tuple[str, InputStamp], ...]

    def recheck(self, file_ops: FileOperationsProtocol, logger: Logger) -> None:
        """Refuse a changed read-only preparation before reporting success or publishing preview."""
        job = self.job
        job.layout.check_paths(job.protected_inputs, (entry.relative_path for entry in job.entries),
                               include_cache=job.conductor.cache_enabled)
        job.layout.check_owner(file_ops, logger)
        recheck_input_stamps(self.input_stamps, file_ops)
        for path, present in job.default_selection:
            if os.path.isfile(path) != present:
                raise TargetError(f'external_change: default resource selection changed: {path}')


def _existing_resource(directory: str, filename: str, selection: Mapping[str, bool]) -> str | None:
    candidate = os.path.join(directory, filename)
    return candidate if selection[candidate] else None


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


def explicit_job_path(value: str | None) -> str | None:
    """Validate an explicit job selector relative to the invocation directory."""
    if value is None:
        return None
    try:
        return os.path.abspath(validate_path_text(value))
    except (ValueError, OSError) as exc:
        raise TargetError(str(exc)) from exc


def read_native_document(reader: TomlReaderProtocol, path: str, description: str, *,
                         snapshot: InputSnapshot, allow_utf8_bom: bool = False) -> Mapping[str, Any]:
    """Read one guarded native TOML resource with role-specific BOM handling."""
    require_no_migration(canonical_path(path))
    try:
        return reader.parse_document(path, snapshot.text(), allow_utf8_bom=allow_utf8_bom)
    except UnicodeDecodeError as error:
        raise ConfigValidationError(f'Invalid {description} {path}: expected UTF-8.') from error


def configured_read_services(conductor: NativeConductor, factory: NativeReadServicesFactoryProtocol
                             ) -> tuple[TomlReaderProtocol, FileOperationsProtocol, Logger]:
    """Use the effective command settings for all post-bootstrap reads."""
    return factory(conductor.file_operation_timeout_seconds, conductor.large_file_threshold_mib,
                   conductor.log_level)


def read_json_material(path: str, description: str, snapshot: InputSnapshot, logger: Logger,
                       *, warn_duplicates: bool) -> Any:
    """Validate the captured JSON tree before using it as input, draft or glossary."""
    try:
        value, duplicates = parse_json_with_duplicate_count(snapshot.text())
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
        path = explicit_job_path(job_path)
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
        _, bootstrap_ops, _ = self._services_factory(DEFAULT_FILE_OPERATION_TIMEOUT,
                                                     DEFAULT_LARGE_FILE_THRESHOLD_MB, DEFAULT_LOG_LEVEL)
        try:
            conductor_snapshot = read_input_snapshot(conductor_path, bootstrap_ops)
            conductor = NativeConductor.from_toml(
                read_native_document(self._reader, conductor_path, 'conductor configuration',
                                     snapshot=conductor_snapshot), conductor_path)
        except (FileOperationError, TargetError) as exc:
            raise ConfigValidationError(str(exc)) from exc
        selection_stamps = [(conductor_path, conductor_snapshot.stamp)]
        defaults = {candidate: os.path.isfile(candidate)
                    for candidate in self.default_paths(path, conductor_dir)}
        manifest = None
        if extension == MANIFEST_EXTENSION:
            bootstrap = conductor.with_session(log_level=options.log_level, cache_dir=conductor.cache_dir,
                                               no_cache=options.no_cache)
            reader, manifest_ops, _ = configured_read_services(bootstrap, self._services_factory)
            try:
                manifest_snapshot = read_input_snapshot(path, manifest_ops)
                selection_stamps.append((path, manifest_snapshot.stamp))
                manifest = MANIFEST_SCHEMA.resolve_document(
                    read_native_document(reader, path, 'job manifest', allow_utf8_bom=True,
                                         snapshot=manifest_snapshot), path)
            except ConfigValidationError as exc:
                raise TargetError(str(exc)) from exc
        job = self.resolve_selection(path, conductor_path, conductor, options, manifest, defaults,
                                     tuple(selection_stamps))
        _, file_ops, logger = configured_read_services(job.conductor, self._services_factory)
        job.layout.check_owner(file_ops, logger)
        return job

    @staticmethod
    def default_paths(path: str, conductor_dir: str) -> tuple[str, ...]:
        """List fallback candidates in the same order for live and planned jobs."""
        base = os.path.dirname(path)
        return tuple(dict.fromkeys((
            os.path.join(base, CONTEXT_FILENAME), os.path.join(base, GLOSSARY_FILENAME),
            os.path.join(conductor_dir, CONTEXT_FILENAME), os.path.join(conductor_dir, PROFILE_FILENAME))))

    @classmethod
    def resolve_selection(cls, path: str, conductor_path: str, conductor: NativeConductor, options: JobOptions,
                          manifest: Mapping[str, Any] | None, defaults: Mapping[str, bool],
                          selection_stamps: tuple[tuple[str, InputStamp], ...] = ()) -> ResolvedJob:
        """Resolve validated documents and guard output paths without opening work state.

        The caller supplies the exact default resource selection and checks ownership
        separately. Migration can therefore verify prepared bytes before publication.
        """
        base = os.path.dirname(path)
        conductor_dir = os.path.dirname(conductor_path)
        if manifest is not None:
            entries = cls._manifest_entries(manifest, base, conductor_dir, defaults)
            work = cls._directory(manifest.get('work_dir'), base)
            cache = cls._directory(manifest.get('cache_dir'), base)
            log_level = options.log_level or manifest.get('log_level')
            kind = 'manifest'
        else:
            stage = options.stage or RUN_STAGE_ALL
            if stage not in NATIVE_RUN_STAGES:
                raise TargetError(f'Unknown stage: {stage}')
            entries = (JobEntry(
                path, os.path.basename(path), stage,
                explicit_job_path(options.profile) or os.path.join(conductor_dir, PROFILE_FILENAME),
                explicit_job_path(options.context) or _existing_resource(base, CONTEXT_FILENAME, defaults)
                or _existing_resource(conductor_dir, CONTEXT_FILENAME, defaults),
                explicit_job_path(options.glossary) or _existing_resource(base, GLOSSARY_FILENAME, defaults),
            ),)
            work = explicit_job_path(options.work_dir)
            cache = explicit_job_path(options.cache_dir)
            log_level = options.log_level
            kind = 'json'
        cls._check_entries(entries)
        work_root = work or os.path.join(conductor_dir, RESULT_DIR_NAME, os.path.basename(path))
        cache_root = cache or conductor.cache_dir
        require_no_migration(work_root)
        layout = NativeWorkLayout.resolve(path, kind, work_root, cache_root,
                                          include_cache=conductor.cache_enabled and not options.no_cache)
        conductor = conductor.with_session(log_level=log_level, cache_dir=layout.cache_dir, no_cache=options.no_cache)
        include_cache = conductor.cache_enabled
        if include_cache:
            require_no_migration(cache_root)
        default_resources = tuple(defaults)
        job = ResolvedJob(path, conductor_path, conductor, layout, entries, default_resources,
                          tuple(defaults.items()), selection_stamps)
        job.layout.check_paths(job.protected_inputs, (entry.relative_path for entry in entries), include_cache=include_cache)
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
    def _manifest_entries(manifest: Mapping[str, Any], base: str, conductor_dir: str,
                          defaults: Mapping[str, bool]) -> tuple[JobEntry, ...]:
        profile = _resolve_resource(manifest.get('profile'), base) or os.path.join(conductor_dir, PROFILE_FILENAME)
        context = (_resolve_resource(manifest.get('context'), base) or _existing_resource(base, CONTEXT_FILENAME, defaults)
                   or _existing_resource(conductor_dir, CONTEXT_FILENAME, defaults))
        glossary = _resolve_resource(manifest.get('glossary'), base) or _existing_resource(base, GLOSSARY_FILENAME, defaults)
        entries = []
        for row in manifest['jobs']:
            if 'stage' in row and 'draft' in row:
                raise TargetError('A manifest job with a draft implies refine; omit its stage.')
            if os.sep == '/' and '\\' in row['input']:
                raise TargetError(f'Invalid job file identity: {row["input"]!r}')
            original = _resolve_resource(row['input'], base)
            assert original is not None
            draft = _resolve_resource(row.get('draft'), base)
            try:
                relative = native_relative_identity(original, base)
            except ValueError as error:
                raise TargetError(f'Invalid job file identity: {original!r}') from error
            entries.append(JobEntry(
                original, relative,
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
                if not valid_native_relative_path(entry.relative_path):
                    raise ValueError('Expected an exact portable native file identity.')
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

    def prepare(self, job: ResolvedJob, check_prompt: PromptReadinessProtocol | None = None, *, can_call_api: bool,
                warn_duplicates: bool = False) -> PreparedJob:
        """Load all selected inputs and profiles before a native stage may execute."""
        reader, file_ops, logger = configured_read_services(job.conductor, self._services_factory)
        profiles: dict[str, NativeProfile] = {}
        templates: dict[tuple[str, str], CompiledPrompt] = {}
        contexts: dict[str, Mapping[str, Any]] = {}
        glossaries: dict[str, Mapping[str, str]] = {}
        context_selectors: dict[str | None, NativeContext] = {}
        glossary_selectors: dict[str | None, NativeGlossary] = {}
        entries = []
        errors: list[str] = []
        stamps = dict(job.selection_stamps)
        physical_stamps = {stamp.physical: stamp for stamp in stamps.values()}

        def capture(path: str) -> InputSnapshot:
            snapshot = read_input_snapshot(path, file_ops)
            previous = stamps.get(path, physical_stamps.get(snapshot.stamp.physical))
            if previous is not None and previous != snapshot.stamp:
                raise TargetError(f'external_change: input changed during preparation: {path}')
            stamps[path] = snapshot.stamp
            physical_stamps[snapshot.stamp.physical] = snapshot.stamp
            return snapshot

        def check_shared_path(path: str, physical: str) -> None:
            if path not in stamps:
                capture(path)
            if stamps[path] != physical_stamps.get(physical):
                raise TargetError(f'external_change: input changed during preparation: {path}')

        for entry in job.entries:
            profile_key = canonical_path(entry.profile_path)
            if profile_key not in profiles:
                try:
                    profiles[profile_key] = NativeProfile.from_toml(
                        read_native_document(reader, entry.profile_path, 'model profile',
                                             snapshot=capture(entry.profile_path)), source=entry.profile_path,
                        environ=self._environ,
                    )
                except (FileOperationError, TargetError) as exc:
                    raise ConfigValidationError(str(exc)) from exc
            check_shared_path(entry.profile_path, profile_key)
            profile = profiles[profile_key]
            diagnostic = f'{entry.relative_path} ({entry.profile_path})'
            if check_prompt is not None:
                errors.extend(f'{diagnostic}: {error}' for error in
                              profile.readiness_errors(entry.required_stages, check_prompt))
            prompts: dict[str, CompiledPrompt] = {}
            for stage in entry.required_stages:
                stage_settings = profile.stages[stage]
                template_key = (profile_key, stage)
                try:
                    if template_key not in templates:
                        templates[template_key] = compile_prompt(stage, stage_settings.system, stage_settings.user)
                    prompts[stage] = templates[template_key]
                except PromptSyntaxError as error:
                    if error.code == 'unresolved_setup_marker':
                        errors.extend(f'{diagnostic}: {error.code}: {message}'
                                      for message in stage_settings.setup_errors())
                    else:
                        errors.append(f'{diagnostic}: {error}')
            if can_call_api:
                for stage in entry.selected_stages:
                    profile.stages[stage].api.require_credentials(stage)
            context = None
            context_key = None
            if entry.context_path is not None:
                context_key = canonical_path(entry.context_path)
                if context_key not in contexts:
                    contexts[context_key] = resolve_context(
                        read_native_document(reader, entry.context_path, 'context catalog', allow_utf8_bom=True,
                                             snapshot=capture(entry.context_path)),
                        entry.context_path)
                check_shared_path(entry.context_path, context_key)
                context = contexts[context_key]
            glossary = None
            glossary_key = None
            if entry.glossary_path is not None:
                glossary_key = canonical_path(entry.glossary_path)
                if glossary_key not in glossaries:
                    material = read_json_material(entry.glossary_path, 'glossary', capture(entry.glossary_path),
                                                   logger, warn_duplicates=warn_duplicates)
                    terms = validate_glossary(material, entry.glossary_path)
                    glossaries[glossary_key] = MappingProxyType(terms)
                check_shared_path(entry.glossary_path, glossary_key)
                glossary = glossaries[glossary_key]
            try:
                if context_key not in context_selectors:
                    context_selectors[context_key] = NativeContext.compile(context)
                if glossary_key not in glossary_selectors:
                    glossary_selectors[glossary_key] = NativeGlossary.compile(glossary)
            except (ValueError, TypeError) as exc:
                raise TargetError(f'Invalid context or glossary material for {entry.relative_path}.') from exc
            original = read_json_material(entry.input_path, 'job input', capture(entry.input_path), logger,
                                           warn_duplicates=warn_duplicates)
            draft = None
            if entry.draft_path is not None:
                draft = read_json_material(entry.draft_path, 'frozen draft', capture(entry.draft_path), logger,
                                            warn_duplicates=warn_duplicates)
                issues = compare_json_structure(original, draft)
                if not issues:
                    issues = compare_draft_markers(original, draft, profile.content)
                if issues:
                    raise TargetError(f'Invalid frozen draft {entry.draft_path}:\n' + '\n'.join(issues))
            entries.append(PreparedEntry(entry, profile, context, glossary, original, draft,
                                         MappingProxyType(prompts), context_selectors[context_key],
                                         glossary_selectors[glossary_key]))
        if errors:
            raise ConfigValidationError('\n'.join(errors))
        catalog = None
        if any(prompt.uses_prefix for item in entries for prompt in item.prompts.values()):
            path = os.path.join(job.layout.work_dir, REQUEST_PREFIXES_FILENAME)
            job.layout.check_paths(job.protected_inputs, (entry.relative_path for entry in job.entries),
                                   include_cache=job.conductor.cache_enabled)
            snapshot = read_prefix_snapshot(path, file_ops)
            stamps[path] = snapshot.stamp
            catalog = load_prefix_catalog(path, job.layout.owner_digest, file_ops, snapshot=snapshot)
        for item in entries:
            prefix_stages = tuple(stage for stage, prompt in item.prompts.items() if prompt.uses_prefix)
            if prefix_stages and catalog is not None:
                original = item.original
                live = {'source': item.source_digest, 'context': item.context_selector.digest,
                        'glossary': item.glossary_selector.digest, 'content': content_digest(item.profile.content)}
                paths = tuple(path.segments for path, _ in string_leaves(original))
                for stage in prefix_stages:
                    catalog.validate_binding(item.entry.relative_path, stage, live, paths)
            for stage, prompt in item.prompts.items():
                for code in prompt.warnings(context_selected=item.context is not None,
                                            glossary_selected=item.glossary is not None,
                                            prefix_verified=stage in prefix_stages):
                    logger.warning(f'{item.entry.relative_path} {stage}.prompts.user: {code}')
        prepared = PreparedJob(job, tuple(entries), catalog, tuple(stamps.items()))
        prepared.recheck(file_ops, logger)
        return prepared
