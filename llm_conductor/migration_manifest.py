"""Adapt the resolved, frozen manifest formats to native job documents."""
from __future__ import annotations

import os
from typing import Any, Mapping

from llm_conductor.constants import (
    MIGRATION_SOURCE_VERSION,
    NATIVE_SCHEMA_VERSION,
    RESULT_DIR_NAME,
    RUN_STAGE_ALL,
    RUN_STAGE_TRANSLATE,
    RUN_STAGE_VERIFY,
    STAGE_REFINE,
    STAGE_TRANSFORM,
    TARGET_CACHE_DIR_NAME,
)
from llm_conductor.exceptions import TargetError
from llm_conductor.interfaces import FileOperationsProtocol, Logger
from llm_conductor.source_contracts import manifest_114, manifest_115
from llm_conductor.toml_render import serialize_document

ReleasedManifest = manifest_114.RunSettings | manifest_115.RunSettings
STAGES = {RUN_STAGE_TRANSLATE: STAGE_TRANSFORM, RUN_STAGE_VERIFY: STAGE_REFINE, RUN_STAGE_ALL: RUN_STAGE_ALL}


def parse_manifest(text: str, path: str, base: str, version: str, io: FileOperationsProtocol,
                   logger: Logger) -> ReleasedManifest:
    """Apply the released parser to the same verified bytes used for source evidence."""
    try:
        if version == MIGRATION_SOURCE_VERSION:
            return manifest_114.RunManifestParser(path, base, io, logger).parse_text(text)
        return manifest_115.RunManifestParser(path, base, io, logger).parse_text(text)
    except (TargetError, ValueError, OverflowError, RecursionError):
        raise TargetError(f'Invalid released manifest or resource path: {path}') from None


def project_manifest(document: Mapping[str, Any], source: ReleasedManifest,
                     profiles: tuple[str | None, ...]) -> tuple[bytes, dict[str, Any]]:
    """Serialize resolved profile choices without leaking a parent path into a manifest.

    Args:
        document: Validated original tables retaining explicit resource bindings.
        source: Effective defaults, stages and source identities.
        profiles: Contained target paths, or None for the conductor default.

    Returns:
        Verified native TOML bytes and the parsed document for selection checks.
    """
    result: dict[str, Any] = {'schema_version': NATIVE_SCHEMA_VERSION}
    if source.verb:
        result['log_level'] = source.verb
    if source.result2target:
        result['work_dir'] = RESULT_DIR_NAME
    if source.cache2target:
        result['cache_dir'] = TARGET_CACHE_DIR_NAME
    if 'stage' in document:
        result['stage'] = STAGES[document['stage']]
    for name in ('context', 'glossary'):
        if name in document:
            result[name] = document[name]

    def relative(path: str) -> str:
        return os.path.relpath(path, source.directory).replace(os.sep, '/')

    # A row cannot cancel a common explicit profile to recover the implicit default.
    if profiles[0] and len(set(profiles)) == 1:
        result['profile'] = relative(profiles[0])
    jobs = []
    for index, (row, profile) in enumerate(zip(document['targets'], profiles, strict=True)):
        entry = source.targets[index]
        job = {'input': entry.relative_path}
        if profile and 'profile' not in result:
            job['profile'] = relative(profile)
        if entry.draft:
            job['draft'] = relative(entry.draft)
        elif 'stage' in row:
            job['stage'] = STAGES[entry.stage]
        for name in ('context', 'glossary'):
            if name in row:
                job[name] = row[name]
        jobs.append(job)
    result['jobs'] = jobs
    return serialize_document(result)
