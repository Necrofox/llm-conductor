"""Recover historical job settings independently of the current request candidate."""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field, replace
from typing import Mapping

from llm_conductor.cli.migration_jobs import PlannedJob, selected_profile
from llm_conductor.cli.migration_plan import retained_toml, verified_snapshot
from llm_conductor.cli.native_jobs import JobEntry
from llm_conductor.constants import MIGRATION_STRICT_BRANCH, MIGRATION_STYLE_BRANCH
from llm_conductor.core.environment import EnvironmentSnapshot
from llm_conductor.core.migration_sources import RetainedDocument, SourceHistory
from llm_conductor.core.native_migration_types import ArchiveRef
from llm_conductor.exceptions import ProgressError
from llm_conductor.interfaces import FileOperationsProtocol, Logger
from llm_conductor.migration_config import (
    ConvertedConfiguration,
    convert_branches,
    released_version,
)
from llm_conductor.migration_context import convert_context
from llm_conductor.migration_manifest import STAGES, parse_manifest
from llm_conductor.native_config import NativeProfile
from llm_conductor.source_contracts.manifest_114 import ResolvedTarget as LegacyTarget


@dataclass(frozen=True)
class HistoricalEntry:
    """Verified released documents and the independently loaded active candidate."""

    original: JobEntry
    model: RetainedDocument
    context: RetainedDocument | None
    branch: str
    active: NativeProfile = field(repr=False)
    fresh_context: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class HistoricalJob:
    """Proof for work conversion, without an assertion of accepted request equality."""

    selection: PlannedJob
    conductor: RetainedDocument
    manifest: RetainedDocument | None
    entries: tuple[HistoricalEntry, ...]


def _branch(conductor: RetainedDocument, model: RetainedDocument, catalog: bytes | None,
            digest: str, expected: str | None, env: EnvironmentSnapshot) -> tuple[str, ConvertedConfiguration]:
    # Compare with the output recorded at conversion. An operator can edit the
    # active profile later without changing which released document was used.
    settings, profile = retained_toml(conductor), retained_toml(model)
    version = released_version(settings, profile, conductor.version)
    converted = convert_branches(version, settings, profile, conductor.path, env, catalog, for_job=True)
    candidates = [name for name, result in converted.items()
                  if hashlib.sha256(result.profile).hexdigest() == digest]
    if expected is not None and expected in candidates:
        return expected, converted[expected]
    if len(candidates) != 1 or expected is not None:
        raise ProgressError(f'Cannot prove the released branch for profile: {model.path}')
    return candidates[0], converted[candidates[0]]


def resolve_job_sources(selected: PlannedJob, io: FileOperationsProtocol, logger: Logger, *,
                        source_version: str | None = None,
                        environ: Mapping[str, str] | None = None) -> HistoricalJob:
    """Bind a later work selection to immutable configuration evidence.

    Args:
        selected: Checked native job with its current destination proofs.
        io: File reader used for source evidence and active profiles.
        logger: Logger for the frozen manifest reader.
        source_version: Optional additional consistency check.
        environ: Environment captured for both releases.

    Returns:
        Original documents, effective entries and a plan carrying the exact
        references to recheck when combined with work actions.

    Raises:
        ProgressError: Required evidence is missing, ambiguous or inconsistent.
        ConfigValidationError: Released or active settings are invalid.
    """
    plan, job = selected.configuration, selected.job
    history = SourceHistory(plan.base, io)
    conductor = history.document('conductor', job.conductor_path)
    version = conductor.version
    if any(value not in (None, version) for value in (source_version, selected.requested_version)):
        raise ProgressError('Selected release contradicts the retained conductor.')
    env = EnvironmentSnapshot(environ)
    manifest = None
    source = selected.source
    references: dict[str, tuple[ArchiveRef, ...]] = {job.conductor_path: (conductor.reference,)}
    if job.layout.job_kind == 'manifest' and source is None:
        manifest = history.document('manifest', job.path)
        if manifest.version != version:
            raise ProgressError(f'Incompatible retained manifest: {job.path}')
        try:
            text = manifest.data.decode('utf-8-sig')
        except UnicodeDecodeError:
            raise ProgressError(f'Invalid retained manifest: {job.path}') from None
        source = parse_manifest(text, job.path, plan.base, version, io, logger)
        resources = history.resources(manifest)
        if len(resources) != len(source.targets):
            raise ProgressError(f'Missing retained manifest resource selection: {job.path}')
        if any((row.context, row.glossary) != (entry.context_path, entry.glossary_path)
               for row, entry in zip(resources, job.entries)):
            raise ProgressError(f'Changed manifest binding: {job.path}')
        references[job.path] = (manifest.reference,)
    if source and len(source.targets) != len(job.entries):
        raise ProgressError(f'Changed manifest selection: {job.path}')

    files = {os.path.normcase(item.target.path): item for item in plan.files}
    profiles: dict[str, NativeProfile] = {}
    entries: list[HistoricalEntry] = []
    branches: dict[tuple[str, str | None, str | None], tuple[str, ConvertedConfiguration]] = {}
    fresh: dict[str, bytes] = {}
    projected: dict[str, bytes | None] = {}
    pending: dict[str, dict[str, str]] = {}
    for index, entry in enumerate(job.entries):
        target = entry.profile_path
        item = files[os.path.normcase(target)]
        primary = item.sources[0].path if item.sources else target
        projection = history.projection(primary)
        if projection and projection.prepared_owner not in (None, job.layout.owner_digest):
            raise ProgressError(f'Prepared profile belongs to another work: {target}')
        model, digest = history.profile(primary, conductor)
        references[target] = (conductor.reference, model.reference)
        context = None
        catalog = None
        if entry.context_path:
            path = entry.context_path
            selected_catalog = files[os.path.normcase(path)]
            if selected_catalog.action == 'replace':
                if history.has_binding('context', path) or selected_catalog.source_version != version:
                    raise ProgressError(f'Conflicting retained context: {path}')
                if path not in fresh:
                    fresh[path] = verified_snapshot(selected_catalog.target, io).data
                catalog = selected_catalog.payload
            else:
                context = history.document('context', path)
                if context.version != version:
                    raise ProgressError(f'Incompatible retained context: {path}')
                catalog = convert_context(retained_toml(context, allow_utf8_bom=True), path)
                references[path] = (context.reference,)
        original = replace(entry, profile_path=model.path)
        expected = None
        if source:
            row = source.targets[index]
            if ((row.original, row.relative_path, row.draft, row.llm_config, STAGES[row.stage], row.glossary)
                    != (entry.input_path, entry.relative_path, entry.draft_path, model.path, entry.stage,
                        entry.glossary_path) or (row.context and row.context != entry.context_path)):
                raise ProgressError(f'Changed manifest binding: {entry.relative_path}')
            expected = (MIGRATION_STRICT_BRANCH if isinstance(row, LegacyTarget) and row.strict
                        else MIGRATION_STYLE_BRANCH)
        if projection:
            if expected is not None and expected != projection.branch:
                raise ProgressError(f'Changed profile branch: {entry.relative_path}')
            expected = projection.branch
        key = (target, entry.context_path, expected)
        if key not in branches:
            branches[key] = _branch(conductor, model, catalog, digest, expected, env)
        branch, converted = branches[key]
        if entry.context_path is not None and entry.context_path in fresh:
            if projected.setdefault(entry.context_path, converted.context) != converted.context:
                raise ProgressError(f'Conflicting context requirements: {entry.context_path}')
            if converted.pending_prompts:
                pending.setdefault(target, {}).update(converted.pending_prompts)
        if target not in profiles:
            profiles[target] = selected_profile(item, io, env)
        entries.append(HistoricalEntry(original, model, context, branch, profiles[target],
                                       fresh.get(entry.context_path) if entry.context_path else None))

    bound = []
    for item in plan.files:
        if item.target.path in projected:
            item = replace(item, payload=projected[item.target.path])
        if item.target.path in pending:
            item = replace(item, pending_prompts=tuple(pending[item.target.path].items()))
        proofs = (*item.proof_dependencies, *references.get(item.target.path, ()))
        bound.append(replace(item, proof_dependencies=tuple(dict.fromkeys(proofs))))
    selection = replace(selected, configuration=replace(plan, files=tuple(bound)), source=source,
                        source_entries=tuple(e.original for e in entries))
    return HistoricalJob(selection, conductor, manifest, tuple(entries))
