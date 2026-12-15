"""Shared verification input and provenance reader for processing and audit."""
import json
import os
from typing import Any, Dict, Iterable, Optional

from llm_conductor.cli.draft_validate import (
    compare_json_structure,
    matching_string_leaves,
)
from llm_conductor.cli.targets import ResultLayout, TargetEntry
from llm_conductor.constants import (
    INPUT_ACCEPTED_TRANSLATION,
    INPUT_FROZEN_DRAFT,
    INPUT_TRANSLATED_VIEW,
    LEAF_ERROR_KIND_SOURCE_STALE,
    STAGE_TRANSLATED,
    VALIDATION_REASON_INVALID_TAG_NESTING,
)
from llm_conductor.core.io import safe_read_file
from llm_conductor.core.leaf_report import (
    LeafStageRecord,
    hash_text,
    legacy_sidecar_v1_reason,
    make_degraded,
    make_ok,
)
from llm_conductor.core.progress_types import ResumeAuditStage
from llm_conductor.core.resume import (
    leaf_input_digest,
    overlay_resume_values,
    source_fingerprint,
)
from llm_conductor.core.review import string_at
from llm_conductor.exceptions import FileOperationError
from llm_conductor.interfaces import (
    ContentRulesProtocol,
    VerificationInputConfigProtocol,
)
from llm_conductor.l10n.leaf_gate import LeafDisposition, classify_leaf_gate
from llm_conductor.l10n.tag_nesting import TagNestingRules


def require_usable_translation(rules: TagNestingRules, original: str, translated: str,
                               location: str) -> None:
    """Reject nesting damage introduced by a previous translation.

    Raises:
        FileOperationError: The reusable translation introduced invalid nesting.
    """
    problem = rules.problem(translated)
    if problem is not None and rules.problem(original) is None:
        raise FileOperationError(
            f"{location}: translated input has {VALIDATION_REASON_INVALID_TAG_NESTING}: {problem}. "
            "Re-run --stage translate with tag nesting validation enabled before verification"
        )


class VerificationInputReader:
    """Read stage inputs and merge translation statuses without writing files."""

    def __init__(self, config: VerificationInputConfigProtocol, layout: ResultLayout) -> None:
        self._config = config
        self._layout = layout
        self._tag_nesting = TagNestingRules.from_config(config.validation)

    def _read_json(self, path: str, description: str) -> Any:
        return safe_read_file(
            path, description, self._config.file_ops, self._config.logger,
            critical=True, as_text=False,
        )

    def _reject_stale_translated_structure(
            self, entry: TargetEntry, source: Any, translated: Any,
    ) -> None:
        """
        Fail verify-only when ``translated/`` no longer matches the original shape.

        Text-only leaf changes at the same path stay allowed (``source_stale``
        handles those). Structural drift must not reach the editor or overwrite
        ``final/``.
        """
        issues = compare_json_structure(source, translated)
        if not issues:
            return
        detail = "\n".join(f"  {issue}" for issue in issues)
        raise FileOperationError(
            f"{entry.relative_path}: translated structure does not match original; "
            f"re-run translate before verify\n{detail}"
        )

    def _load_leaves_sidecar(self, entry: TargetEntry) -> None:
        """
        Load translation statuses for verify-only gates (degraded / missing / stale).

        Missing sidecar: verification still runs; log once that skip protection
        is unavailable. Loading a translation record enables
        ``translation_missing`` skips for that file only.
        Schema v1 sidecars are rejected with an instruction to re-run translate.
        """
        path = self._layout.leaves_path(entry)
        if not os.path.isfile(path):
            if self._config.leaf_outcomes.note_sidecar_missing():
                self._config.logger.warning(
                    "Leaf status sidecar missing; verification cannot apply "
                    "translation_degraded / translation_missing gates (status "
                    "is not inferred from string equality)."
                )
            return
        try:
            payload = self._read_json(path, "leaf status sidecar")
        except FileOperationError as exc:
            self._config.logger.warning(f"Failed to load leaf status sidecar {path}: {exc}")
            return
        if not isinstance(payload, dict):
            return
        v1_reason = legacy_sidecar_v1_reason(payload)
        if v1_reason is not None:
            raise FileOperationError(
                f"{entry.relative_path}: leaf status sidecar uses schema v1 "
                f"({v1_reason}); re-run translate to regenerate schema v2 "
                f"sidecars before verify"
            )
        self._config.leaf_outcomes.merge_sidecar(entry.relative_path, payload)

    def original(self, entry: TargetEntry) -> Any:
        """Read the original JSON tree for a target entry.

        Raises:
            FileOperationError: The original cannot be read as JSON.
        """
        return self._read_json(entry.source_path, "input data")

    def _committed_translations(self, source: Any, saved: ResumeAuditStage) -> Dict[str, str]:
        """Reconcile accepted inputs before applying an overlay or verify gates."""
        records: Dict[str, LeafStageRecord] = {}
        overlay: Dict[str, str] = {}
        whole_source_matches = (
            saved.header is not None
            and saved.header.source_digest == source_fingerprint(source)
        )
        for path, leaf in saved.leaves.items():
            try:
                segments = json.loads(path)
            except (TypeError, ValueError) as exc:
                raise FileOperationError(f"Invalid committed translation path: {path}") from exc
            if not isinstance(segments, list) or any(type(part) not in (str, int) for part in segments):
                raise FileOperationError(f"Invalid committed translation path: {path}")
            original = string_at(source, segments)
            if original is None:
                continue
            previous = self._config.leaf_outcomes.get_translation_record(path)
            if leaf.input_digest:
                compatible = leaf.input_digest == leaf_input_digest(original)
                stale = not compatible
            else:
                compatible = whole_source_matches or (
                    previous is not None and not previous.degraded
                    and previous.source_hash == hash_text(original)
                    and previous.output_hash == hash_text(leaf.value)
                )
                stale = previous is not None and previous.source_hash is not None and (
                    previous.source_hash != hash_text(original)
                )
            if compatible:
                overlay[path] = leaf.value
                records[path] = make_ok(original, leaf.value)
            elif stale:
                records[path] = make_degraded(original, LEAF_ERROR_KIND_SOURCE_STALE)
            else:
                self._config.logger.warning(
                    f"Cannot confirm committed translation input for leaf {path}; "
                    "skipping verification until translation metadata is restored."
                )
        self._config.leaf_outcomes.replace_translation_records(records)
        return overlay

    def verification_input(
        self,
        entry: TargetEntry,
        source: Any,
        saved: Optional[ResumeAuditStage] = None,
        *,
        rules: ContentRulesProtocol,
        translated_stale: bool = False,
    ) -> Any:
        """
        Read the tree verify-only would send.

        A draft is returned unchanged. Without a draft, accepted translations
        replace leaves and sidecar provenance when a committed stage is provided.
        Eligible translated leaves are checked using the selected profile's rules.

        Raises:
            FileOperationError: Input is unreadable, incompatible, or has invalid nesting
                in a translated leaf eligible for verification.
        """
        if entry.draft_path is not None:
            return self._read_json(entry.draft_path, "draft data")
        if saved is None and translated_stale:
            raise FileOperationError(
                f'{entry.relative_path}: translated view is stale; run --stage translate '
                '--continue before verification, or select an explicit frozen draft'
            )
        translated_path = self._layout.stage_path(STAGE_TRANSLATED, entry)
        data = self._read_json(translated_path, "translated data")
        self._reject_stale_translated_structure(entry, source, data)
        self._load_leaves_sidecar(entry)
        overlay = None
        if saved is not None and saved.header is not None:
            overlay = self._committed_translations(source, saved)
        if overlay:
            data = overlay_resume_values(data, overlay)
        if self._tag_nesting is not None:
            for path, original, translated in matching_string_leaves(
                source, data, max_depth=self._config.max_recursion_depth,
            ):
                key = path.report_key()
                disposition = classify_leaf_gate(
                    value=translated, leaf_path=key, is_verification=True,
                    original_data=original, rules=rules, outcomes=self._config.leaf_outcomes,
                )
                if disposition is not LeafDisposition.PROCEED:
                    continue
                location = f"{entry.relative_path} verification leaf {key}"
                require_usable_translation(self._tag_nesting, original, translated, location)
        return data


def verification_provenance(entry: TargetEntry, accepted_paths: Iterable[str]) -> tuple[str, Dict[str, str]]:
    """Describe actual verification inputs independently of answer provenance."""
    if entry.draft_path is not None:
        return INPUT_FROZEN_DRAFT, {}
    return INPUT_TRANSLATED_VIEW, dict.fromkeys(accepted_paths, INPUT_ACCEPTED_TRANSLATION)

