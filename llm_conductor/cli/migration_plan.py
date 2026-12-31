"""Read-only configuration selection and shared profile migration planning."""
from __future__ import annotations

import hashlib
import os
import tomllib
from dataclasses import replace
from typing import Any, Mapping

from llm_conductor.cli.locations import NativeConfigLocations
from llm_conductor.constants import (
    CONTEXT_FILENAME,
    LLM_CONFIG_FILENAME,
    MIGRATION_SOURCE_VERSION,
    MIGRATION_STRICT_BRANCH,
    MIGRATION_STRICT_PROFILE_SUFFIX,
    NATIVE_SOURCE_VERSIONS,
    PROFILE_FILENAME,
)
from llm_conductor.core.access import require_account_owner
from llm_conductor.core.environment import EnvironmentSnapshot
from llm_conductor.core.input_snapshot import InputSnapshot, read_input_snapshot
from llm_conductor.core.migration_guard import require_no_migration
from llm_conductor.core.migration_sources import RetainedDocument, SourceHistory
from llm_conductor.core.native_migration_types import (
    Action,
    ArchiveRef,
    FileProof,
    PlannedFile,
    VerifiedMigrationPlan,
)
from llm_conductor.core.paths import validate_path_text
from llm_conductor.exceptions import ConfigValidationError, ProgressError
from llm_conductor.interfaces import EvidenceReaderProtocol
from llm_conductor.l10n.native_prompt import compile_prompt
from llm_conductor.migration_config import convert_branches, released_version
from llm_conductor.migration_context import convert_context
from llm_conductor.native_config import NativeConductor, NativeProfile, resolve_context
from llm_conductor.source_contracts import schema_114


def capture_file(path: str, io: EvidenceReaderProtocol) -> FileProof:
    """Capture a selected path after checking for interrupted migrations."""
    require_no_migration(path)
    return FileProof.read(path, io)


def verified_snapshot(proof: FileProof, io: EvidenceReaderProtocol) -> InputSnapshot:
    """Bind the parsed data to the exact file and permissions used for installation."""
    if proof.destination is None:
        raise ConfigValidationError(f'Missing configuration document: {proof.path}')
    snapshot = read_input_snapshot(proof.path, io)
    if (snapshot.stamp.digest != proof.digest
            or snapshot.stamp.identity != proof.destination.identity[:2]):
        raise ProgressError(f'external_change: {proof.path}')
    proof.verify(io)
    return snapshot


def read_migration_document(proof: FileProof, io: EvidenceReaderProtocol, *,
                            allow_utf8_bom: bool = False) -> dict[str, Any]:
    """Parse a verified TOML input using its role-specific encoding rules."""
    snapshot = verified_snapshot(proof, io)
    try:
        return tomllib.loads(snapshot.data.decode('utf-8-sig' if allow_utf8_bom else 'utf-8'))
    except (ValueError, OverflowError, RecursionError):
        raise ConfigValidationError(f'Invalid UTF-8 TOML document: {proof.path}') from None


def plan_catalog(context: FileProof, io: EvidenceReaderProtocol, version: str | None = None) -> PlannedFile | None:
    """Validate the selected native catalog or project an unversioned source."""
    if context.destination is None:
        return None
    document = read_migration_document(context, io, allow_utf8_bom=True)
    if version is not None and 'schema_version' not in document:
        data = convert_context(document, context.path)
        return PlannedFile(context, 'context', 'replace', data, source_version=version)
    try:
        resolve_context(document, context.path)
    except (ConfigValidationError, OverflowError):
        raise ConfigValidationError(f'Invalid or incompatible native context: {context.path}') from None
    return PlannedFile(context, 'context', 'unchanged')


def _with_context(base: str, files: list[PlannedFile], context: FileProof,
                  item: PlannedFile | None, notices: tuple[str, ...]) -> VerifiedMigrationPlan:
    if item is None:
        return VerifiedMigrationPlan(base, tuple(files), inputs=(context,), notices=notices)
    return VerifiedMigrationPlan(base, (*files, item), notices=notices)


def check_profile_grammar(profile: NativeProfile) -> None:
    """Compile ready stages on repeat, preserving explicitly unfinished setup."""
    for stage in profile.stages.values():
        if not stage.setup_errors():
            compile_prompt(stage.name, stage.system, stage.user)


def _current_plan(base: str, config: FileProof, document: dict[str, Any], profile: FileProof,
                  context: FileProof, io: EvidenceReaderProtocol, env: EnvironmentSnapshot, *,
                  explicit: bool, requested: str | None) -> VerifiedMigrationPlan:
    try:
        NativeConductor.from_toml(document, config.path)
    except (ConfigValidationError, OverflowError):
        raise ConfigValidationError(f'Invalid native conductor configuration: {config.path}') from None
    if profile.destination is None:
        raise ConfigValidationError(f'Missing native profile: {profile.path}. Select a profile explicitly, '
                                    'for example migrate --profile llm.toml from its directory.')
    model = read_migration_document(profile, io)
    if explicit and 'schema_version' not in model:
        return _late_profile(config, profile, model, context, io, env, requested)
    files = [PlannedFile(config, 'conductor', 'unchanged'), PlannedFile(profile, 'profile', 'unchanged')]
    try:
        current = NativeProfile.from_toml(model, source=profile.path, environ=env)
        check_profile_grammar(current)
    except (ConfigValidationError, OverflowError):
        raise ConfigValidationError(f'Invalid or incompatible native profile: {profile.path}') from None
    notices = tuple(error for stage in current.stages.values() for error in stage.setup_errors())
    return _with_context(base, files, context, plan_catalog(context, io), notices)


def profile_destination(source: str, *, strict: bool = False) -> str:
    """Choose a native filename from the source role and the proved branch."""
    directory, name = os.path.split(source)
    if os.path.normcase(name) == LLM_CONFIG_FILENAME:
        name = PROFILE_FILENAME
    if strict:
        name = os.path.splitext(name)[0] + MIGRATION_STRICT_PROFILE_SUFFIX
    return os.path.join(directory, name)


def copy_notice(path: str) -> str:
    """Identify a local profile copy without disclosing the settings it carries."""
    return (f'Local profile copy: {path}. It may contain credentials. '
            'Later edits to the main profile will not be synchronized.')


def profile_target(original: FileProof, path: str, profile_bytes: bytes,
                   io: EvidenceReaderProtocol) -> tuple[FileProof, Action]:
    """Check identity, bytes and account ownership before reusing an existing profile."""
    target = original if path == original.path else capture_file(path, io)
    action: Action
    if target == original:
        action = 'replace'
    else:
        if target.destination and target.digest != hashlib.sha256(profile_bytes).hexdigest():
            raise ProgressError(f'Conflicting profile destination: {target.path}')
        if target.destination:
            require_account_owner(target.path)
            target.verify(io)
        action = 'unchanged' if target.destination else 'create'
    return target, action


def retained_toml(source: RetainedDocument, *, allow_utf8_bom: bool = False) -> dict[str, Any]:
    """Read a verified source without exposing its TOML in parse errors."""
    try:
        return tomllib.loads(source.data.decode('utf-8-sig' if allow_utf8_bom else 'utf-8'))
    except (ValueError, RecursionError, OverflowError):
        raise ConfigValidationError(f'Invalid retained configuration: {source.path}') from None


def _late_profile(config: FileProof, original: FileProof, model: Mapping[str, Any], context: FileProof,
                  io: EvidenceReaderProtocol, env: EnvironmentSnapshot, requested: str | None) -> VerifiedMigrationPlan:
    """Convert an explicitly selected released profile without replacing the active conductor."""
    base = os.path.dirname(config.path)
    history = SourceHistory(base, io)
    prior = history.document('conductor', config.path)
    conductor = retained_toml(prior)
    version = released_version(conductor, model, requested or prior.version)
    if version != prior.version:
        raise ConfigValidationError('Selected release contradicts the retained conductor.')
    saved = history.original_model(original.path)
    if saved and (saved.reference.digest != original.digest or saved.version != version):
        raise ProgressError(f'Selected profile differs from its retained source: {original.path}')

    item = plan_catalog(context, io, version)
    catalog = item.payload if item else None
    proofs: tuple[ArchiveRef, ...] = ()
    if item and item.action == 'unchanged':
        previous = history.document('context', context.path)
        if previous.version != version:
            raise ProgressError(f'Incompatible context history: {context.path}')
        catalog = convert_context(retained_toml(previous, allow_utf8_bom=True), context.path)
        proofs = (previous.reference,)

    files = [PlannedFile(config, 'conductor', 'unchanged')]
    if profile_destination(original.path) != original.path:
        files.append(PlannedFile(original, 'profile', 'unchanged' if saved else 'archive',
                                 source_version=None if saved else version))
    notices: list[str] = []
    branches = convert_branches(version, conductor, model, config.path, env, catalog)
    if len({converted.context for converted in branches.values()}) != 1:
        raise ProgressError(f'Conflicting context requirements: {context.path}')
    for branch, converted in branches.items():
        strict = branch == MIGRATION_STRICT_BRANCH
        path = profile_destination(original.path, strict=strict)
        target, action = profile_target(original, path, converted.profile, io)
        if saved:
            bound, digest = history.profile(path, prior)
            if bound != saved or digest != hashlib.sha256(converted.profile).hexdigest():
                raise ProgressError(f'Cannot reproduce the retained profile: {path}')
            # Keep the original identity when restoring a removed destination.
            files.append(PlannedFile(target, 'profile', action, converted.profile,
                                     dependencies=(prior.reference, saved.reference), proof_dependencies=proofs))
        else:
            files.append(PlannedFile(target, 'profile', action, converted.profile, sources=(original,),
                                     source_version=version, dependencies=(prior.reference,), proof_dependencies=proofs))
        if item and converted.context is not None:
            if item.action == 'unchanged' and hashlib.sha256(converted.context).hexdigest() != context.digest:
                raise ProgressError(f'Current context differs from the selected conversion: {context.path}')
            if item.action == 'replace':
                item = replace(item, payload=converted.context)
        notices.extend(converted.notices)
        if strict:
            notices.append(f'Select the strict branch with --profile "{path}".')
    return _with_context(base, files, context, item, tuple(dict.fromkeys(notices)))


class ReleasedSelection:
    """Collect one consistent physical effect per destination for a released selection."""

    def __init__(self, config: FileProof, conductor: Mapping[str, Any], version: str,
                 io: EvidenceReaderProtocol, env: EnvironmentSnapshot):
        self.config = config
        self.conductor = conductor
        self.version = version
        self.io = io
        self.env = env
        self.files: dict[str, PlannedFile] = {}
        self.notices: list[str] = []
        self._converted: set[tuple[str, str | None]] = set()
        if version == MIGRATION_SOURCE_VERSION:
            heartbeat = schema_114.CONDUCTOR_SCHEMA.resolve(conductor)['heartbeat']
            if heartbeat['interval']:
                self.notices.append('Removed the active heartbeat leaf trigger. The time interval is preserved.')

    def add(self, item: PlannedFile) -> None:
        """Reject competing sources or context-dependent bytes for a shared path."""
        key = os.path.normcase(item.target.path)
        if self.files.setdefault(key, item) != item:
            raise ProgressError(f'Conflicting migration destinations: {item.target.path}')

    def _profile(self, original: FileProof, path: str, profile_bytes: bytes) -> PlannedFile:
        target, action = profile_target(original, path, profile_bytes, self.io)
        return PlannedFile(target, 'profile', action, profile_bytes,
                           sources=(original, self.config), source_version=self.version)

    def select(self, original: FileProof, model: Mapping[str, Any], catalog: PlannedFile | None, *,
               for_job: bool = False) -> None:
        """Verify both possible branches against this particular context selection."""
        key = (original.path, catalog.target.path if catalog else None)
        if key in self._converted:
            return
        branches = convert_branches(self.version, self.conductor, model, self.config.path,
                                    self.env, catalog.payload if catalog else None, for_job=for_job)
        for branch, converted in branches.items():
            self.add(PlannedFile(self.config, 'conductor', 'replace', converted.conductor,
                                 source_version=self.version))
            if profile_destination(original.path) != original.path:
                self.add(PlannedFile(original, 'profile', 'archive', source_version=self.version))
            strict = branch == MIGRATION_STRICT_BRANCH
            path = profile_destination(original.path, strict=strict)
            self.add(replace(self._profile(original, path, converted.profile), pending_prompts=converted.pending_prompts))
            if catalog:
                self.add(replace(catalog, payload=converted.context))
            self.notices.extend(converted.notices)
            if strict:
                self.notices.append(f'Select the strict branch with --profile "{path}".')
        self._converted.add(key)

    def local_profile(self, path: str, directory: str) -> str:
        """Reuse a protected local copy when the selected branch cannot be referenced."""
        item = self.files[os.path.normcase(path)]
        assert item.payload is not None
        local = os.path.join(directory, os.path.basename(path))
        existing = self.files.get(os.path.normcase(local))
        if existing and existing.sources == item.sources and existing.payload == item.payload:
            return existing.target.path
        self.add(replace(self._profile(item.sources[0], local, item.payload), pending_prompts=item.pending_prompts))
        self.notices.append(copy_notice(local))
        return local

    def plan(self, inputs: tuple[FileProof, ...]) -> VerifiedMigrationPlan:
        """Freeze the selected effects and dependencies without installing them."""
        return VerifiedMigrationPlan(os.path.dirname(self.config.path), tuple(self.files.values()),
                                     inputs=inputs, notices=tuple(dict.fromkeys(self.notices)))


def plan_configuration(app_dir: str, io: EvidenceReaderProtocol, *, config: str | None = None,
                       profile: str | None = None, context: str | None = None, source_version: str | None = None,
                       environ: Mapping[str, str] | None = None) -> VerifiedMigrationPlan:
    """Prepare a selected configuration after recovery, without discovering work.

    Args:
        app_dir: Entry point directory for the default conductor.
        io: File operations for verified input snapshots.
        config: Explicit conductor path, overriding LLMC_CONFIG.
        profile: Optional source profile path relative to the invocation directory.
        context: Explicit catalog path, replacing the optional conductor sibling.
        source_version: Explicit interpretation for ambiguous unversioned documents.
        environ: Environment captured once for location and credential resolution.

    Returns:
        One plan for native_migration.apply, including a byte-stable current repeat.

    Raises:
        ConfigValidationError: The selection cannot be converted by this planner.
        FileOperationError: A destination is unsafe or inaccessible.
        TargetError: An input changed while it was being read.
        ProgressError: Input evidence changed or an existing target conflicts.
    """
    if source_version is not None and source_version not in NATIVE_SOURCE_VERSIONS:
        raise ConfigValidationError('Unsupported --source-version.')
    env = EnvironmentSnapshot(environ)
    locations = NativeConfigLocations.resolve(app_dir, config, profile, env)
    config_proof = capture_file(locations.conductor_path, io)
    conductor = read_migration_document(config_proof, io)
    base = os.path.dirname(config_proof.path)
    try:
        catalog_path = validate_path_text(context) if context is not None else os.path.join(base, CONTEXT_FILENAME)
    except ValueError:
        raise ConfigValidationError('Invalid context path.') from None
    catalog = capture_file(catalog_path, io)
    if context is not None and catalog.destination is None:
        raise ConfigValidationError(f'Missing selected context: {catalog.path}')
    if 'schema_version' in conductor:
        return _current_plan(base, config_proof, conductor, capture_file(locations.profile_path, io), catalog, io, env,
                             explicit=profile is not None, requested=source_version)

    source_path = locations.profile_path if profile is not None else os.path.join(base, LLM_CONFIG_FILENAME)
    original = capture_file(source_path, io)
    model = read_migration_document(original, io)
    version = released_version(conductor, model, source_version)
    selection = ReleasedSelection(config_proof, conductor, version, io, env)
    item = plan_catalog(catalog, io, version)
    selection.select(original, model, item)
    return selection.plan(() if item else (catalog,))
