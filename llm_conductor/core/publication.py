"""Reconstruct complete JSON views from proven, local accepted answers."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from llm_conductor.constants import (
    PUBLICATION_ACCEPTED,
    PUBLICATION_BLOCKED,
    PUBLICATION_DEPTH_LIMIT,
    PUBLICATION_MISSING,
    PUBLICATION_ORIGINAL,
    PUBLICATION_SKIPPED,
    PUBLICATION_TRANSLATION,
    PUBLICATION_VERIFICATION,
    STAGE_REDACTED,
    STAGE_TRANSLATED,
)
from llm_conductor.core.resume import source_fingerprint
from llm_conductor.l10n.context import KeyPath


@dataclass(frozen=True)
class PublicationAnswer:
    """One stage's proven answer or its reason for having no answer."""

    status: str
    value: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class FilePublication:
    """A reconstructed output and its publication accounting."""

    tree: Any
    report: dict[str, Any]


def build_file_publication(
    source: Any,
    *,
    relative_path: str,
    output_path: str,
    stage: str,
    translations: Mapping[str, PublicationAnswer],
    verifications: Mapping[str, PublicationAnswer],
    translates: bool,
    verifies: bool,
    max_depth: int,
) -> FilePublication:
    """Build a full tree without inventing accepted answers for missing leaves.

    Args:
        source: Original JSON tree, never mutated.
        relative_path: Portable file identity.
        output_path: Destination of the final view.
        stage: Effective run-stage selection.
        translations: Proven local translations and known translation skips.
        verifications: Proven local verification decisions.
        translates: Include translation obligations in completeness.
        verifies: Include verification obligations and answers.
        max_depth: Existing pipeline traversal limit.

    Returns:
        The reconstructed tree and a report independent of write success.
        Excluded subtrees retain their original references.
    """
    stages = {
        name: dict.fromkeys((PUBLICATION_ACCEPTED, PUBLICATION_MISSING,
                             PUBLICATION_SKIPPED, PUBLICATION_BLOCKED), 0)
        for name, selected in ((STAGE_TRANSLATED, translates), (STAGE_REDACTED, verifies))
        if selected
    }
    origins = dict.fromkeys((PUBLICATION_ORIGINAL, PUBLICATION_TRANSLATION, PUBLICATION_VERIFICATION), 0)
    fallback = dict.fromkeys((PUBLICATION_ORIGINAL, PUBLICATION_TRANSLATION), 0)
    issues: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []

    def walk(node: Any, path: KeyPath, depth: int) -> Any:
        if depth > max_depth:
            excluded.append({'leaf_path': list(path.segments), 'reason': PUBLICATION_DEPTH_LIMIT})
            return node
        if isinstance(node, dict):
            return {key: walk(value, path.append(key), depth + 1) for key, value in node.items()}
        if isinstance(node, list):
            return [walk(value, path.append(index), depth + 1) for index, value in enumerate(node)]
        if not isinstance(node, str):
            return node
        key = path.report_key()
        translation = translations.get(key)
        verification = verifications.get(key) if verifies else None
        value, origin = node, PUBLICATION_ORIGINAL
        if translation is not None and translation.value is not None:
            value, origin = translation.value, PUBLICATION_TRANSLATION
        if verification is not None and verification.value is not None:
            value, origin = verification.value, PUBLICATION_VERIFICATION
        origins[origin] += 1
        missing = False
        for name, answer in ((STAGE_TRANSLATED, translation), (STAGE_REDACTED, verification)):
            if name not in stages:
                continue
            if answer is None:
                raise ValueError(f'Missing publication decision for {relative_path} {name} {key}')
            counts = stages[name]
            if answer.status == PUBLICATION_BLOCKED:
                counts[PUBLICATION_BLOCKED] += 1
                counts[PUBLICATION_MISSING] += 1
            else:
                counts[answer.status] += 1
            if answer.status in (PUBLICATION_MISSING, PUBLICATION_BLOCKED):
                missing = True
                issues.append({
                    'relative_path': relative_path, 'stage': name,
                    'leaf_path': list(path.segments), 'reason': answer.reason,
                    'output_origin': origin,
                })
        if missing and origin in fallback:
            fallback[origin] += 1
        return value

    tree = walk(source, KeyPath(), 0)
    missing_count = sum(counts[PUBLICATION_MISSING] for counts in stages.values())
    return FilePublication(tree, {
        'relative_path': relative_path, 'stage': stage, 'output_path': output_path,
        'source_digest': source_fingerprint(source), 'output_digest': source_fingerprint(tree),
        'written': False, 'complete': missing_count == 0, 'stages': stages,
        'accepted_translation': stages.get(STAGE_TRANSLATED, {}).get(PUBLICATION_ACCEPTED, 0),
        'accepted_verification': stages.get(STAGE_REDACTED, {}).get(PUBLICATION_ACCEPTED, 0),
        'missing': missing_count,
        'skipped': sum(counts[PUBLICATION_SKIPPED] for counts in stages.values()),
        'fallback_translation': fallback[PUBLICATION_TRANSLATION],
        'fallback_original': fallback[PUBLICATION_ORIGINAL],
        'output_origins': origins, 'issues': issues, 'excluded_subtrees': excluded,
    })
